//! Session controls for one shared resolver. Only its last subscriber may stop it.

use super::{ResolverControl, ResolverControlOutcome, ResolverStopHandle, ResolverTerminalReport};
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

/// The result and its cleanup receipt are published under the same lock as an interrupt.
pub(crate) struct Subscriptions<M = ()> {
    state: Mutex<State<M>>,
}

struct State<M> {
    members: BTreeMap<u64, M>,
    next_id: u64,
    stopping: Option<ResolverControlOutcome>,
    resolver: Option<ResolverStopHandle>,
    retired: Option<bool>,
}

impl<M> Default for Subscriptions<M> {
    fn default() -> Self {
        Self {
            state: Mutex::new(State {
                members: BTreeMap::new(),
                next_id: 0,
                stopping: None,
                resolver: None,
                retired: None,
            }),
        }
    }
}

pub(crate) enum Target {
    Discovery { observe_resolver: bool },
    Packages(super::preparation::Preparation),
}

pub(crate) struct Subscription<M> {
    group: Arc<Subscriptions<M>>,
    target: Target,
    id: u64,
    detached: watch::Sender<Option<ResolverControlOutcome>>,
}

impl<M> Subscriptions<M> {
    pub(crate) fn subscribe(self: &Arc<Self>, member: M, target: Target) -> Subscription<M> {
        let mut state = self.state.lock().expect("resolver subscription lock");
        let id = state.next_id;
        state.next_id += 1;
        state.members.insert(id, member);
        Subscription {
            group: self.clone(),
            target,
            id,
            detached: watch::channel(None).0,
        }
    }

    pub(crate) fn with_members<T>(&self, read: impl FnOnce(&BTreeMap<u64, M>) -> T) -> T {
        read(
            &self
                .state
                .lock()
                .expect("resolver subscription lock")
                .members,
        )
    }

    pub(crate) fn register(
        &self,
        resolver: ResolverStopHandle,
    ) -> Result<(), ResolverControlOutcome> {
        let mut state = self.state.lock().expect("resolver subscription lock");
        if let Some(outcome) = state.stopping {
            return Err(outcome);
        }
        state.resolver = Some(resolver);
        Ok(())
    }

    pub(crate) fn clear(&self) {
        self.state
            .lock()
            .expect("resolver subscription lock")
            .resolver = None;
    }

    pub(crate) fn finish(
        &self,
        retired: bool,
        publish: impl FnOnce(Option<ResolverControlOutcome>),
    ) {
        let mut state = self.state.lock().expect("resolver subscription lock");
        state.retired = Some(retired);
        publish(state.stopping);
    }

    pub(crate) fn cancel(&self) -> Result<(), String> {
        let resolver = {
            let mut state = self.state.lock().expect("resolver subscription lock");
            state.stopping = Some(ResolverControlOutcome::Cancelled);
            state.resolver.clone()
        };
        resolver.map_or(Ok(()), |resolver| resolver.stop())
    }
}

impl<M> Subscription<M> {
    pub(crate) fn detached(&self) -> watch::Receiver<Option<ResolverControlOutcome>> {
        self.detached.subscribe()
    }

    fn leave(&self, outcome: ResolverControlOutcome) -> Result<bool, String> {
        let resolver = {
            let mut state = self.group.state.lock().expect("resolver subscription lock");
            if state.retired.is_some() {
                return Ok(false);
            }
            if state.members.remove(&self.id).is_some() {
                if !state.members.is_empty() {
                    self.detached.send_replace(Some(outcome));
                    return Ok(true);
                }
            } else if self.detached.borrow().is_some()
                || outcome != ResolverControlOutcome::Cancelled
                || state.stopping != Some(ResolverControlOutcome::Interrupted)
            {
                return Ok(false);
            }
            state.stopping = Some(outcome);
            state.resolver.clone()
        };
        match (resolver, outcome) {
            (Some(resolver), ResolverControlOutcome::Interrupted) => resolver.interrupt(),
            (resolver, ResolverControlOutcome::Cancelled) => {
                let stopped = resolver.map_or(Ok(()), |resolver| resolver.stop());
                if let Target::Packages(host) = &self.target {
                    host.request_close();
                }
                stopped.map(|()| true)
            }
            (None, ResolverControlOutcome::Interrupted) => Ok(true),
        }
    }
}

impl<M: Send> ResolverControl for Subscription<M> {
    fn stop(&self) -> Result<(), String> {
        self.leave(ResolverControlOutcome::Cancelled).map(|_| ())
    }
    fn interrupt(&self) -> Result<bool, String> {
        self.leave(ResolverControlOutcome::Interrupted)
    }
    fn phase(&self) -> Option<&'static str> {
        if self.cleanup_confirmed() {
            return None;
        }
        match self.target {
            Target::Discovery { observe_resolver } => {
                if observe_resolver
                    && let Some(resolver) = &self
                        .group
                        .state
                        .lock()
                        .expect("resolver subscription lock")
                        .resolver
                {
                    return resolver.phase_observation().phase();
                }
                Some("startup")
            }
            Target::Packages(_) => Some("dependency preparation"),
        }
    }
    fn control_outcome(&self) -> Option<ResolverControlOutcome> {
        *self.detached.borrow()
    }
    fn cleanup_confirmed(&self) -> bool {
        self.detached.borrow().is_some()
            || self
                .group
                .state
                .lock()
                .expect("resolver subscription lock")
                .retired
                == Some(true)
    }
    fn retirement_confirmed(&self) -> bool {
        self.cleanup_confirmed()
    }
    fn terminal_report(&self) -> Option<ResolverTerminalReport> {
        None
    }
}

impl<M> Drop for Subscription<M> {
    fn drop(&mut self) {
        self.group
            .state
            .lock()
            .expect("resolver subscription lock")
            .members
            .remove(&self.id);
    }
}
