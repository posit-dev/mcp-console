use super::startup::Discovered;
use crate::resolver::subscriptions::Subscriptions;
use std::sync::Arc;
use tokio::sync::watch;

pub(super) struct Discovery {
    pub(super) result: watch::Sender<Option<Result<Arc<Discovered>, String>>>,
    pub(super) owner_settled: watch::Sender<bool>,
    pub(super) subscribers: Arc<Subscriptions>,
}

impl Discovery {
    pub(super) fn new() -> Arc<Self> {
        Arc::new(Self {
            result: watch::channel(None).0,
            // Only an admitted default startup has a reservation to release.
            // EOF can finish discovery without starting the owner.
            owner_settled: watch::channel(true).0,
            subscribers: Arc::default(),
        })
    }

    pub(super) fn finish(&self, result: Result<Arc<Discovered>, String>) {
        self.subscribers.finish(|| {
            self.result.send_replace(Some(result));
        });
    }
}
