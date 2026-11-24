use std::sync::Arc;

use common_types::ClickHouseEvent;

use crate::{
    app_context::AppContext,
    error::{EventError, UnhandledError},
    metric_consts::EXCEPTION_PROCESSING_PIPELINE,
    modes::processing::batch_budget::BatchBudget,
    stages::{
        adaptive_ingestion::AdaptiveIngestionStage,
        alerting::AlertingStage,
        grouping::GroupingStage,
        linking::LinkingStage,
        post_processing::{PostProcessingHandler, PostProcessingStage},
        pre_processing::{PreProcessingContext, PreProcessingStage},
        rate_limiting::RateLimitingStage,
        resolution::ResolutionStage,
    },
    types::{
        batch::Batch,
        exception_event::{
            ExceptionEvent, Finalized, Fingerprinted, Linked, Parsed, PipelineItem, RateChecked,
            Resolved,
        },
        stage::{Stage, StageResult},
    },
};

pub struct ExceptionEventPipeline {
    app_context: Arc<AppContext>,
    isolate_event_failures: bool,
}

impl ExceptionEventPipeline {
    pub fn new(app_context: Arc<AppContext>, isolate_event_failures: bool) -> Self {
        Self {
            app_context,
            isolate_event_failures,
        }
    }
}

pub type EventPipelineItem = Result<ClickHouseEvent, EventError>;
pub type HandledError = EventError;

pub type ParsedPipelineItem = PipelineItem<Parsed>;
pub type ResolvedPipelineItem = PipelineItem<Resolved>;
pub type FingerprintedPipelineItem = PipelineItem<Fingerprinted>;
pub type LinkedPipelineItem = PipelineItem<Linked>;
pub type RateCheckedPipelineItem = PipelineItem<RateChecked>;
pub type FinalizedPipelineItem = PipelineItem<Finalized>;

impl Stage for ExceptionEventPipeline {
    type Input = ParsedPipelineItem;
    type Output = FinalizedPipelineItem;

    fn name(&self) -> &'static str {
        EXCEPTION_PROCESSING_PIPELINE
    }

    async fn process(self, batch: Batch<Self::Input>) -> StageResult<Self> {
        let mut budget = BatchBudget::start(self.app_context.main_lane_budget);
        let budget_deadline = budget.deadline();
        // Resolve stack traces and the event-level release
        let batch = batch
            .apply_stage(ResolutionStage::from(&self.app_context))
            .await
            .inspect(|_| budget.end_stage("resolution"))?;
        if !self.isolate_event_failures {
            // A caller that cannot take a per-event failure retries the whole batch, so the
            // other events must not create issues, produce, or charge rate limits first.
            if let Some(Err(err @ EventError::ProcessingFailed { .. })) = batch
                .inner_ref()
                .iter()
                .find(|item| matches!(item, Err(EventError::ProcessingFailed { .. })))
            {
                return Err(UnhandledError::Other(err.to_string()));
            }
        }
        batch
            // Group events by fingerprint
            .apply_stage(GroupingStage::from(&self.app_context))
            .await
            .inspect(|_| budget.end_stage("grouping"))?
            // Link events to issues and suppress
            .apply_stage(LinkingStage {
                budget_deadline,
                ..LinkingStage::from(&self.app_context)
            })
            .await
            .inspect(|_| budget.end_stage("linking"))?
            // Drop rate-limited events as soon as issue_id is known — before
            // alerting/enrichment, so spike detection never counts them.
            .apply_stage(RateLimitingStage::from(&self.app_context))
            .await
            .inspect(|_| budget.end_stage("rate_limiting"))?
            .apply_stage(AdaptiveIngestionStage::from(&self.app_context))
            .await
            .inspect(|_| budget.end_stage("adaptive_ingestion"))?
            // Send internal events for alerting
            .apply_stage(AlertingStage::from(&self.app_context))
            .await
            .inspect(|_| budget.end_stage("alerting"))
    }
}

pub fn create_pre_post_processing<
    T: TryInto<ExceptionEvent<Parsed>, Error = EventError> + Clone,
    O,
>(
    capacity: usize,
    handler: PostProcessingHandler<T, O>,
) -> (PreProcessingStage<T>, PostProcessingStage<T, O>) {
    let preprocess_ctx = PreProcessingContext::new(capacity);
    let preprocessing_stage = PreProcessingStage::new(preprocess_ctx.clone());
    let postprocessing_stage = PostProcessingStage::new(preprocess_ctx.clone(), handler);
    (preprocessing_stage, postprocessing_stage)
}
