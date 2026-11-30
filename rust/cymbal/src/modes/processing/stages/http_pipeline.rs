use std::{collections::HashSet, sync::Arc};

use common_ingestion_response::codes;

use crate::{
    app_context::AppContext,
    error::{contain_failure, EventError, UnhandledError},
    metric_consts::{HTTP_EXCEPTION_PIPELINE, POST_PROCESSING_STAGE, SHED_EVENTS},
    modes::processing::{lane::Lane, team_db_slots::TEAM_BUSY},
    stages::pipeline::{create_pre_post_processing, ExceptionEventPipeline, HandledError},
    types::{
        batch::Batch,
        event::{AnyEvent, ProcessOutcome, PropertiesContainer},
        exception_event::{ExceptionEvent, Finalized},
        stage::{Stage, StageResult},
    },
};

const HOT_TEAM_MESSAGE: &str = "the team went over its database slot limit in the hot window";

pub struct HttpEventPipeline {
    app_context: Arc<AppContext>,
    isolate_event_failures: bool,
    lane: Option<Lane>,
}

impl HttpEventPipeline {
    pub fn new(
        app_context: Arc<AppContext>,
        isolate_event_failures: bool,
        lane: Option<Lane>,
    ) -> Self {
        Self {
            app_context,
            isolate_event_failures,
            lane,
        }
    }
}

impl Stage for HttpEventPipeline {
    type Input = AnyEvent;
    type Output = ProcessOutcome;

    fn name(&self) -> &'static str {
        HTTP_EXCEPTION_PIPELINE
    }

    async fn process(self, batch: Batch<Self::Input>) -> StageResult<Self> {
        // Counted before any processing starts, so the count covers every event of a hot team.
        let shed_teams = match &self.app_context.team_db_slots {
            Some(slots) => {
                let hot =
                    slots.record_hot_arrivals(batch.inner_ref().iter().map(|event| event.team_id));
                if slots.sheds_hot_teams(self.lane) {
                    hot
                } else {
                    HashSet::new()
                }
            }
            None => HashSet::new(),
        };
        let (preprocess, postprocess) =
            create_pre_post_processing(batch.len(), Box::new(handle_result));
        // Sanitize first: pre-processing keeps this copy and returns it unchanged on failure.
        let drop_team_ids = self.app_context.drop_code_variables_team_ids.clone();
        let batch = batch.map(
            |mut event, ()| {
                event.drop_adaptive_ingestion_properties();
                if drop_team_ids.contains(&event.team_id) {
                    event.drop_code_variables();
                } else {
                    event.mask_code_variables();
                }
                event
            },
            &mut (),
        );
        let mut shed = 0;
        let batch = batch.apply_stage(preprocess).await?.map(
            |item, shed: &mut u64| match item {
                Ok(event) if shed_teams.contains(&event.team_id()) => {
                    *shed += 1;
                    Err(EventError::shed(TEAM_BUSY, HOT_TEAM_MESSAGE))
                }
                item => item,
            },
            &mut shed,
        );
        if shed > 0 {
            metrics::counter!(SHED_EVENTS, "stage" => "start", "code" => TEAM_BUSY).increment(shed);
        }
        batch
            .apply_stage(ExceptionEventPipeline::new(
                self.app_context.clone(),
                self.isolate_event_failures,
                self.lane,
            ))
            .await?
            .apply_stage(postprocess)
            .await
    }
}

fn handle_result(
    mut original: AnyEvent,
    processed: Result<ExceptionEvent<Finalized>, HandledError>,
) -> Result<ProcessOutcome, UnhandledError> {
    let attached = match processed {
        Ok(props) => original.set_properties(props.into_clickhouse_properties()),
        Err(EventError::Suppressed(_)) => return Ok(ProcessOutcome::Dropped("suppressed")),
        Err(EventError::SuppressedByRule(_)) => {
            return Ok(ProcessOutcome::Dropped("suppressed_by_rule"))
        }
        Err(EventError::RateLimitedPerIssue(_)) => {
            return Ok(ProcessOutcome::Dropped("rate_limited_per_issue"))
        }
        Err(EventError::RateLimitedProject(_)) => {
            return Ok(ProcessOutcome::Dropped("rate_limited_project"))
        }
        Err(EventError::ProcessingFailed {
            code,
            message,
            retriable,
        }) => return Ok(ProcessOutcome::unprocessed(code, message, retriable)),
        Err(err) => original.attach_error(err.to_string()),
    };
    Ok(match contain_failure(POST_PROCESSING_STAGE, attached)? {
        Ok(()) => ProcessOutcome::Ok(original),
        Err(EventError::ProcessingFailed {
            code,
            message,
            retriable,
        }) => ProcessOutcome::unprocessed(code, message, retriable),
        Err(err) => ProcessOutcome::Failed {
            code: codes::INVALID_INPUT,
            message: err.to_string(),
        },
    })
}
