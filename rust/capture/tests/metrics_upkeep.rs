//! This file is its own test binary because it installs the global metrics recorder and
//! replaces the global allocator to count the bytes that the recorder holds.

use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicUsize, Ordering};

use capture::prometheus::{setup_metrics_recorder, CAPTURE_EDGE_TO_NOW_SECONDS};
use common_metrics::RECORDER_UPKEEP_INTERVAL;

struct CountingAllocator;

static ALLOCATED_BYTES: AtomicUsize = AtomicUsize::new(0);

unsafe impl GlobalAlloc for CountingAllocator {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let ptr = System.alloc(layout);
        if !ptr.is_null() {
            ALLOCATED_BYTES.fetch_add(layout.size(), Ordering::Relaxed);
        }
        ptr
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        System.dealloc(ptr, layout);
        ALLOCATED_BYTES.fetch_sub(layout.size(), Ordering::Relaxed);
    }
}

#[global_allocator]
static ALLOCATOR: CountingAllocator = CountingAllocator;

fn allocated_bytes() -> usize {
    ALLOCATED_BYTES.load(Ordering::Relaxed)
}

#[tokio::test(start_paused = true)]
async fn recorder_releases_histogram_samples_when_nothing_scrapes() {
    const SAMPLES: usize = 1_000_000;

    let _handle = setup_metrics_recorder("capture".to_string(), "events");
    let histogram = metrics::histogram!(CAPTURE_EDGE_TO_NOW_SECONDS);

    let baseline = allocated_bytes();
    for i in 0..SAMPLES {
        histogram.record((i % 1_000) as f64);
    }
    let held = allocated_bytes().saturating_sub(baseline);
    assert!(
        held >= SAMPLES * 8,
        "expected the recorder to hold the samples until upkeep runs, but it holds only {held} bytes"
    );

    // The recorder frees drained sample blocks through epoch-based reclamation, which makes
    // progress only while threads keep pinning the epoch, and recording a sample pins it.
    // So the test keeps recording between upkeep runs, as a service under traffic does.
    for _ in 0..10 {
        tokio::time::advance(RECORDER_UPKEEP_INTERVAL).await;
        tokio::task::yield_now().await;
        for i in 0..1_000 {
            histogram.record(i as f64);
        }
        if allocated_bytes().saturating_sub(baseline) < held / 10 {
            return;
        }
    }
    panic!(
        "the recorder still holds {} of {held} bytes after 10 upkeep intervals without a scrape",
        allocated_bytes().saturating_sub(baseline)
    );
}
