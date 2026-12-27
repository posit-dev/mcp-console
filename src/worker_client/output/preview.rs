//! Bounded ordered text projection, independent of raw-file retention.

use super::{Content, utf8_prefix_length};
use crate::transcript::{Owner, ResultFragment, ResultOrigin};
use std::collections::BTreeSet;
use std::sync::Arc;

/// Rendered execution preview, including state and omission notices.
/// The MCP adapter can prepend separate notices for planned bundle paths.
pub(crate) const TEXT_BYTES: usize = 8 * 1024;
const COLLECT_BYTES: usize = 2 * TEXT_BYTES;
const CONTROL_BYTES: usize = TEXT_BYTES / 2;
pub(super) const IMAGE_BYTES: usize = 8 * 1024 * 1024;
const IMAGE_METADATA_BYTES: usize = 64 * 1024;
const IMAGE_EVENTS: usize = 4096;

mod source;
pub(super) use source::Source;
use source::{Location, Summary, include_origin};

#[derive(Clone)]
pub(super) enum Part {
    Text(String),
    Gap(Gap),
    Notice(Control),
    Information(String),
    // Ephemeral text projections share the retained image until MCP rendering.
    Image(Arc<Content>),
    /// Only the first omitted image contributes a marker to the wire.
    ImageGap,
    /// A gap in the report, independent of the combined wire marker. Images
    /// follow the enclosing receipt until it is sealed.
    Boundary(Option<ResultOrigin>),
    Source(Source),
    Summary(Summary),
}

impl Part {
    fn visible(&self) -> bool {
        !matches!(self, Self::Source(_) | Self::Boundary(_))
    }
}

#[derive(Clone, Copy, Default)]
pub(super) struct Gap {
    bytes: u64,
    notices: u64,
}

#[derive(Clone, Default)]
pub(super) struct Preview {
    pub(super) parts: Vec<Part>,
    /// Owner of the next evaluation status, independent of the other parts.
    /// Composition and recovery carry the rendered controls themselves.
    pub(super) status_owner: Option<Owner>,
    collected_bytes: usize,
    image_bytes: usize,
    image_metadata_bytes: usize,
    image_events: usize,
    omitted_images: u64,
    omitted_image_bytes: u64,
    attributed_omitted_images: u64,
    omitted_image_origin: Option<ResultOrigin>,
    recorded_omitted_images: u64,
    omitted_artifacts: Location,
    omitted_controls: u64,
    omitted_control_bytes: u64,
    /// The outcome of the reply's bounded wait for the recording writer.
    writer: crate::transcript::WriterState,
}

#[derive(Clone, Copy)]
enum ProjectionMode {
    Measure,
    Inspect,
    Record,
}

impl Preview {
    pub(super) fn inspection_copy(&self) -> Self {
        let mut preview = self.clone();
        for part in &mut preview.parts {
            if let Part::Source(source) = part {
                source.file = source
                    .file
                    .as_ref()
                    .map(crate::transcript::OutputRecord::inspection_copy);
            }
        }
        preview
    }

    /// Whether the bounded rendering carries an omission marker that names
    /// retained files a reader may open. Omitted output that no file retained
    /// does not count: the recording writer cannot change what its marker
    /// says. `phase` is the phase notice the reply will add, with whether it
    /// joins the cell clock.
    pub(super) fn cites_recording(&self, phase: Option<(&str, bool)>) -> bool {
        let mut probe = self.inspection_copy();
        probe.bound();
        if let Some((phase, cell_clock)) = phase {
            probe.phase_before_terminal(phase, cell_clock);
            probe.bound();
        }
        probe.omission().cites(&probe.omitted_artifacts)
    }

    /// The combined accounting of every omitted text interval.
    fn omission(&self) -> Summary {
        let mut summary = Summary::default();
        let mut gap = Gap::default();
        for part in &self.parts {
            match part {
                Part::Gap(omitted) => {
                    gap.bytes += omitted.bytes;
                    gap.notices += omitted.notices;
                }
                Part::Source(source) => {
                    if gap.bytes != 0 {
                        summary.gap.bytes += gap.bytes;
                        summary.gap.notices += gap.notices;
                        summary.source(source);
                    }
                    gap = Gap::default();
                }
                Part::Summary(omitted) => summary.extend(omitted.clone()),
                _ => {}
            }
        }
        if gap.bytes != 0 {
            summary.gap.bytes += gap.bytes;
            summary.gap.notices += gap.notices;
            summary.source(&Source::default());
        }
        summary
    }

    /// Apply the outcome of the reply's wait for the recording writer: place
    /// each write failure the writer reported before the first interval of the
    /// file it truncated, and let the omission marker qualify the files it
    /// names when the writer is still behind or recording stopped.
    ///
    /// The writer hands over each report once. `recoverable` holds the copies
    /// that return an aggregate reply's sessions when it is not delivered, so
    /// they receive the same outcome as the reply.
    pub(super) fn recording_settled<'a>(
        &'a mut self,
        writer: crate::transcript::WriterState,
        recoverable: impl Iterator<Item = &'a mut Preview>,
    ) {
        let failures: Vec<_> = self
            .parts
            .iter()
            .filter_map(|part| match part {
                Part::Source(Source {
                    file: Some(file), ..
                }) => file.take_notice().map(|notice| (file.clone(), notice)),
                _ => None,
            })
            .collect();
        for preview in recoverable.chain(std::iter::once(self)) {
            preview.writer = writer;
            let mut failures: Vec<_> = failures.iter().collect();
            for part in std::mem::take(&mut preview.parts) {
                if let Part::Source(Source {
                    file: Some(file),
                    owner,
                    ..
                }) = &part
                    && let Some(index) = failures
                        .iter()
                        .position(|(failed, _)| failed.same_file(file))
                {
                    let (_, notice) = failures.swap_remove(index);
                    preview.notice_at(
                        format!("[{notice}]\n"),
                        owner.map_or(ResultOrigin::Connection, ResultOrigin::Interval),
                    );
                }
                preview.parts.push(part);
            }
        }
    }

    pub(super) fn phase_before_terminal(&mut self, phase: &str, cell_clock: bool) {
        if let Some(progress) = self.parts.iter_mut().rev().find_map(|part| match part {
            Part::Notice(control) if cell_clock && control.head.starts_with("\n[elapsed: ") => {
                Some(control)
            }
            _ => None,
        }) {
            assert!(
                progress.head.ends_with(']') && progress.tail.is_empty() && progress.omitted == 0
            );
            progress.head.pop();
            progress.head.push_str(&format!("; phase: {phase}]"));
            return;
        }
        let Some(Part::Notice(terminal)) = self.parts.pop() else {
            unreachable!("a phase response has a terminal banner");
        };
        let prefix = if self.ends_with_newline() { "" } else { "\n" };
        self.notice_at(
            format!("{prefix}[phase: {phase}]"),
            ResultOrigin::Connection,
        );
        self.control(terminal);
    }

    pub(super) fn text(&mut self, text: &str) {
        if text.is_empty() {
            return;
        }
        // Never copy an oversized publication in full into retained state.
        if text.len() > COLLECT_BYTES {
            let head = utf8_prefix_length(text, TEXT_BYTES);
            let tail = suffix_start(text, TEXT_BYTES);
            self.push_text(&text[..head]);
            self.parts.push(Part::Gap(Gap {
                bytes: (tail - head) as u64,
                notices: 0,
            }));
            self.push_text(&text[tail..]);
        } else {
            self.push_text(text);
        }
        // Amortize compaction over a bounded batch of new text. Tiny writes
        // append in place; they do not recopy the retained head and tail.
        if self.collected_bytes > COLLECT_BYTES + TEXT_BYTES {
            self.trim(COLLECT_BYTES);
        }
    }

    fn push_text(&mut self, text: &str) {
        if text.is_empty() {
            return;
        }
        self.collected_bytes += text.len();
        if let Some(Part::Text(previous)) = self.parts.last_mut() {
            previous.push_str(text);
        } else {
            self.parts.push(Part::Text(text.to_owned()));
        }
    }

    pub(super) fn gap(&mut self, bytes: u64) {
        self.omitted(Gap { bytes, notices: 0 });
    }

    fn omitted(&mut self, gap: Gap) {
        if gap.bytes != 0 {
            if let Some(Part::Gap(previous)) = self.parts.last_mut() {
                previous.bytes += gap.bytes;
                previous.notices += gap.notices;
            } else {
                self.parts.push(Part::Gap(gap));
            }
        }
    }

    pub(super) fn notice_at(&mut self, message: String, origin: ResultOrigin) {
        self.control(Control::new(message, Some(origin)));
    }

    pub(super) fn evaluation_status(&mut self, text: String) {
        let origin = self
            .status_owner
            .map_or(ResultOrigin::Call, ResultOrigin::Interval);
        let mut status = Control::new(text, Some(origin));
        status.evaluation_status = true;
        self.control(status);
    }

    /// A poll heading is part of the interval it introduces. The enclosing
    /// session section always ends with a receipt, even for an empty poll.
    pub(super) fn session_heading(&mut self, name: &str, status: &str) {
        let name = serde_json::json!(name);
        self.control(Control::new(
            format!("[session: {name}; status: {status}]\n"),
            None,
        ));
    }

    fn control(&mut self, mut control: Control) {
        // A sealed interval can begin with a notice before it is composed with
        // earlier output. Apply its line boundary at that composition point too.
        if !self.is_empty() && !self.ends_with_newline() && !control.head.starts_with('\n') {
            control.head.insert(0, '\n');
        }
        self.parts.push(Part::Notice(control));
        self.trim_controls(COLLECT_BYTES, TEXT_BYTES);
    }

    fn trim_controls(&mut self, limit: usize, each: usize) {
        // Repeated input reports may accumulate before a cut. Preserve the latest
        // active report and summarize older reports when their storage is exhausted.
        let previous = self.omitted_controls;
        let mut remaining = limit;
        for part in self.parts.iter_mut().rev() {
            if let Part::Notice(control) = part {
                if !control.trim(remaining.min(each)) {
                    self.omitted_controls += 1;
                    self.omitted_control_bytes += control.bytes();
                    if let Some(origin) = control.origin
                        && origin.owner().is_some()
                    {
                        *part = Part::Boundary(Some(origin));
                        continue;
                    }
                    control.head.clear();
                    control.tail.clear();
                    control.omitted = 0;
                }
                remaining -= control.len();
            }
        }
        if self.omitted_controls != previous {
            self.parts
                .retain(|part| !matches!(part, Part::Notice(control) if control.bytes() == 0));
            self.coalesce_boundaries();
        }
    }

    // Trimming can join gaps, even across receipt boundaries. Keep one
    // position per affected submission or interval between surviving fragments.
    fn coalesce_boundaries(&mut self) {
        let mut origins = BTreeSet::new();
        self.parts.retain(|part| match part {
            Part::Boundary(origin) => origins.insert(*origin),
            Part::Text(_) | Part::Information(_) | Part::Image(_) | Part::Notice(_) => {
                origins.clear();
                true
            }
            _ => true,
        });
    }

    pub(super) fn information(&mut self, text: String) {
        if text.len() > COLLECT_BYTES {
            self.omitted(Gap {
                bytes: text.len() as u64,
                notices: text.len() as u64,
            });
        } else {
            self.collected_bytes += text.len();
            self.parts.push(Part::Information(text));
            if self.collected_bytes > COLLECT_BYTES + TEXT_BYTES {
                self.trim(COLLECT_BYTES);
            }
        }
    }

    pub(super) fn admits_image(&self, data: &str, mime_type: &str) -> bool {
        self.image_events < IMAGE_EVENTS
            && data.len() <= IMAGE_BYTES.saturating_sub(self.image_bytes)
            && mime_type.len() <= IMAGE_METADATA_BYTES.saturating_sub(self.image_metadata_bytes)
    }

    pub(super) fn omit_image(&mut self, bytes: usize) {
        if self.omitted_images == 0 {
            self.parts.push(Part::ImageGap);
        }
        if !matches!(self.parts.last(), Some(Part::Boundary(None))) {
            self.parts.push(Part::Boundary(None));
        }
        self.omitted_images = self.omitted_images.saturating_add(1);
        self.omitted_image_bytes = self.omitted_image_bytes.saturating_add(bytes as u64);
    }

    pub(super) fn image(&mut self, content: Arc<Content>) {
        let Content::Image {
            data,
            mime_type,
            artifact,
        } = content.as_ref()
        else {
            unreachable!("only image content enters the independent image budget")
        };
        if !self.admits_image(data, mime_type) {
            self.recorded_omitted_images += u64::from(artifact.is_some());
            if let Some(artifact) = artifact {
                self.omitted_artifacts.add_artifact(artifact);
            }
            self.omit_image(data.len());
            return;
        }
        self.image_bytes += data.len();
        self.image_metadata_bytes += mime_type.len();
        self.image_events += 1;
        self.parts.push(Part::Image(content));
    }

    pub(super) fn source(&mut self, mut source: Source) {
        self.attribute_image_omissions(
            self.omitted_images - self.attributed_omitted_images,
            source.origin(),
        );
        let mut has_text = false;
        let mut has_content = false;
        for part in self.parts.iter_mut().rev() {
            match part {
                Part::Source(_) => break,
                Part::Text(_) | Part::Gap(_) | Part::Information(_) => has_text = true,
                Part::Image(_) | Part::Notice(_) => has_content = true,
                Part::Boundary(None) => *part = Part::Boundary(Some(source.origin())),
                Part::Boundary(Some(_)) | Part::Summary(_) | Part::ImageGap => {}
            }
        }
        if !has_text {
            // Notices and images need ownership, but no raw-text receipt. Release empty
            // logs so completion can publish without another poll.
            if let Some(file) = source.file.take() {
                file.publish();
            }
            if !has_content {
                return;
            }
        }
        self.parts.push(Part::Source(source));
        self.summarize_sources();
    }

    fn attribute_image_omissions(&mut self, count: u64, origin: ResultOrigin) {
        if count == 0 {
            return;
        }
        include_origin(&mut self.omitted_image_origin, origin);
        self.attributed_omitted_images += count;
    }

    /// Bind call-specific controls before another operation can collect the
    /// response. Interval and submission receipts already have an owner.
    pub(super) fn bind_call(&mut self, origin: ResultOrigin) {
        self.status_owner = None;
        for part in &mut self.parts {
            if let Part::Notice(control) = part
                && control.origin == Some(ResultOrigin::Call)
            {
                control.origin = Some(origin);
            }
        }
    }

    /// Integrator operations can keep returning output to MCP without a
    /// single reply being assembled. Reserve one collection buffer for the
    /// positions whose entire interval has left the pending preview. Keep
    /// them in order, independently of the wire totals and visible content.
    pub(super) fn bound_pending_gaps(&mut self) {
        self.retain_gaps(COLLECT_BYTES / size_of::<Part>());
    }

    /// The first assembly already recorded each cell's status. Retry the
    /// banners on the wire without appending them to those cells again.
    pub(super) fn prepare_replay(&mut self) {
        for part in &mut self.parts {
            if let Part::Notice(control) = part
                && control.evaluation_status
            {
                control.origin = Some(ResultOrigin::Connection);
            }
        }
        self.retain_gaps(0);
    }

    fn retain_gaps(&mut self, limit: usize) {
        let mut gaps = self
            .parts
            .iter()
            .filter(|part| matches!(part, Part::Boundary(Some(_))));
        if gaps.nth(limit).is_none() {
            return;
        }
        let retained: BTreeSet<_> = self
            .parts
            .iter()
            .filter_map(|part| match part {
                Part::Source(source) => Some(source.origin()),
                Part::Summary(summary) => summary.origin,
                Part::Notice(control) => control.origin,
                _ => None,
            })
            .chain(self.omitted_image_origin)
            .collect();
        let mut detached = 0;
        self.parts.retain(|part| match part {
            Part::Boundary(Some(origin)) if !retained.contains(origin) => {
                detached += 1;
                detached <= limit
            }
            _ => true,
        });
    }

    pub(super) fn extend(&mut self, other: Self) {
        for part in other.parts {
            match part {
                Part::Text(text) => self.text(&text),
                Part::Gap(gap) => self.omitted(gap),
                Part::Notice(control) => self.control(control),
                Part::Information(text) => self.information(text),
                Part::Boundary(origin) => self.parts.push(Part::Boundary(origin)),
                Part::ImageGap => {
                    if let Some(origin) = other.omitted_image_origin {
                        self.attribute_image_omissions(other.attributed_omitted_images, origin);
                    }
                    if self.omitted_images == 0 {
                        self.parts.push(Part::ImageGap);
                    }
                    self.omitted_images += other.omitted_images;
                    self.omitted_image_bytes += other.omitted_image_bytes;
                    self.recorded_omitted_images += other.recorded_omitted_images;
                    self.omitted_artifacts
                        .extend(other.omitted_artifacts.clone());
                }
                Part::Image(image) => self.image(image),
                Part::Source(source) => self.source(source),
                Part::Summary(summary) => self.parts.push(Part::Summary(summary)),
            }
        }
        self.omitted_controls += other.omitted_controls;
        self.omitted_control_bytes += other.omitted_control_bytes;
        self.summarize_sources();
    }

    pub(super) fn is_empty(&self) -> bool {
        !self.parts.iter().any(Part::visible)
            && self.omitted_images == 0
            && self.omitted_controls == 0
    }

    pub(super) fn ends_with_newline(&self) -> bool {
        match self.last_visible() {
            Some(Part::Text(text) | Part::Information(text)) => text.ends_with('\n'),
            Some(Part::Notice(control)) => control.ends_with_newline(),
            Some(Part::Summary(_)) => true,
            _ => false,
        }
    }

    /// Whether the last visible part is text that ends mid-line. A notice
    /// occupies its own line, so it never leaves a line open for later output.
    pub(super) fn ends_with_partial_text_line(&self) -> bool {
        matches!(
            self.last_visible(),
            Some(Part::Text(text) | Part::Information(text)) if !text.ends_with('\n')
        )
    }

    pub(super) fn last_visible(&self) -> Option<&Part> {
        self.parts.iter().rev().find(|part| part.visible())
    }

    pub(super) fn starts_with_text(&self) -> bool {
        matches!(
            self.parts.iter().find(|part| part.visible()),
            Some(Part::Text(_) | Part::Notice(_) | Part::Information(_) | Part::Gap(_))
        )
    }

    fn trim(&mut self, limit: usize) {
        let total: u64 = self
            .parts
            .iter()
            .map(|part| match part {
                Part::Text(text) | Part::Information(text) => text.len() as u64,
                Part::Gap(gap) => gap.bytes,
                Part::Summary(summary) => summary.gap.bytes,
                _ => 0,
            })
            .sum();
        if total <= limit as u64 {
            return;
        }
        let head_end = (limit / 2) as u64;
        let tail_start = total.saturating_sub((limit - limit / 2) as u64);
        let mut position = 0u64;
        let mut parts = Vec::new();
        for part in std::mem::take(&mut self.parts) {
            match part {
                Part::Text(text) => {
                    let head =
                        utf8_prefix_length(&text, head_end.saturating_sub(position) as usize);
                    let tail = if position + text.len() as u64 > tail_start {
                        suffix_start(&text, (position + text.len() as u64 - tail_start) as usize)
                    } else {
                        text.len()
                    }
                    .max(head);
                    if head != 0 {
                        parts.push(Part::Text(text[..head].to_owned()));
                    }
                    if tail > head {
                        parts.push(Part::Gap(Gap {
                            bytes: (tail - head) as u64,
                            notices: 0,
                        }));
                    }
                    if tail < text.len() {
                        parts.push(Part::Text(text[tail..].to_owned()));
                    }
                    position += text.len() as u64;
                }
                Part::Gap(gap) => {
                    position += gap.bytes;
                    parts.push(Part::Gap(gap));
                }
                Part::Summary(summary) => {
                    position += summary.gap.bytes;
                    parts.push(Part::Summary(summary));
                }
                Part::Information(text) => {
                    let end = position + text.len() as u64;
                    if end <= head_end || position >= tail_start {
                        parts.push(Part::Information(text));
                    } else {
                        parts.push(Part::Gap(Gap {
                            bytes: text.len() as u64,
                            notices: text.len() as u64,
                        }));
                    }
                    position = end;
                }
                other => parts.push(other),
            }
        }
        for part in parts {
            match (self.parts.last_mut(), part) {
                // Adjacent omissions need only one position, even for an
                // arbitrarily long alternating stream.
                (Some(Part::Gap(_) | Part::Boundary(None)), Part::Boundary(None)) => {}
                (Some(Part::Gap(previous)), Part::Gap(gap)) => {
                    previous.bytes += gap.bytes;
                    previous.notices += gap.notices;
                }
                (Some(Part::Text(previous)), Part::Text(text)) => previous.push_str(&text),
                (_, part) => self.parts.push(part),
            }
        }
        self.collected_bytes = self
            .parts
            .iter()
            .map(|part| match part {
                Part::Text(text) | Part::Information(text) => text.len(),
                _ => 0,
            })
            .sum();
        self.summarize_sources();
    }

    /// Fully omitted intervals no longer need live per-file receipts. Account
    /// them once, then keep one summary at the first such omission. Text-bearing
    /// intervals retain their own receipts so later trims can update their counts.
    fn summarize_sources(&mut self) {
        let mut start = 0;
        for end in 0..self.parts.len() {
            let Part::Source(source) = &self.parts[end] else {
                continue;
            };
            let parts = &self.parts[start..end];
            if !parts.iter().any(|part| {
                matches!(
                    part,
                    Part::Text(_) | Part::Information(_) | Part::Notice(_) | Part::Image(_)
                )
            }) {
                let mut gap = Gap::default();
                for part in parts {
                    if let Part::Gap(omitted) = part {
                        gap.bytes += omitted.bytes;
                        gap.notices += omitted.notices;
                    }
                }
                let origin = source.origin();
                let mut summary = Summary::new(source, gap);
                for part in &mut self.parts[start..=end] {
                    if matches!(part, Part::Source(_)) && gap.bytes != 0 && origin.owner().is_some()
                    {
                        *part = Part::Boundary(Some(origin));
                    } else if matches!(part, Part::Gap(_) | Part::Source(_)) {
                        *part = Part::Summary(std::mem::take(&mut summary));
                    }
                }
            }
            start = end + 1;
        }
        let mut combined = Summary::default();
        let mut first = None;
        for (index, part) in self.parts.iter_mut().enumerate() {
            if let Part::Summary(summary) = part
                && summary.gap.bytes != 0
            {
                first.get_or_insert(index);
                combined.extend(std::mem::take(summary));
            }
        }
        if let Some(first) = first {
            self.parts[first] = Part::Summary(combined);
        }
        self.parts
            .retain(|part| !matches!(part, Part::Summary(summary) if summary.gap.bytes == 0));
        self.coalesce_boundaries();
    }

    /// Reserve notices first, then divide ordinary text between its head and tail.
    pub(super) fn render_recorded(&mut self) -> (Vec<Content>, Vec<crate::transcript::ResultPart>) {
        self.bound();
        let projection = self.project(ProjectionMode::Record);
        (
            projection.content.expect("rendered projection"),
            projection.parts,
        )
    }

    /// Inspect the same bounded rendering without publishing receipts or
    /// accounting omissions as if a client had received the output. `writer`
    /// is what the recording already knows; see `Transcript::writer_state`.
    pub(super) fn render_preview(
        &mut self,
        writer: crate::transcript::WriterState,
    ) -> Vec<Content> {
        self.writer = writer;
        self.bound();
        self.project(ProjectionMode::Inspect)
            .content
            .expect("rendered preview")
    }

    pub(super) fn bound(&mut self) {
        let mut allowance = TEXT_BYTES;
        loop {
            self.trim(allowance);
            let mut bytes = self.project(ProjectionMode::Measure).text_bytes;
            if bytes > TEXT_BYTES {
                self.trim_controls(CONTROL_BYTES, TEXT_BYTES / 8);
                bytes = self.project(ProjectionMode::Measure).text_bytes;
            }
            if bytes <= TEXT_BYTES {
                return;
            }
            assert!(
                allowance > 0,
                "bounded response notices exceed the complete result budget"
            );
            // Reserve notices in small blocks so incidental path and count widths
            // do not continually move the visible text boundaries.
            allowance = allowance.saturating_sub(bytes - TEXT_BYTES) / 128 * 128;
        }
    }

    pub(super) fn publish_output_records(&self) {
        for part in &self.parts {
            if let Part::Source(Source {
                file: Some(file), ..
            }) = part
            {
                file.publish();
            }
        }
    }

    fn project(&self, mode: ProjectionMode) -> Projection {
        let account = matches!(mode, ProjectionMode::Record);
        let mut projection = Projection {
            content: (!matches!(mode, ProjectionMode::Measure)).then(Vec::new),
            text_bytes: 0,
            parts: Vec::new(),
        };
        if self.omitted_controls != 0 {
            let notice = format!(
                "[control preview: omitted {} earlier notices ({} rendered UTF-8 bytes); not retained]\n",
                self.omitted_controls, self.omitted_control_bytes,
            );
            // This total can combine controls from earlier operations. The
            // ordered boundaries below mark their individual report gaps.
            projection.text(&notice, ResultOrigin::Connection);
        }
        // Recompute after each trim. Sizing and delivery use exactly the same
        // combined notice, without retaining a list of omitted source paths.
        let mut summary = self.omission();
        let mut marker = (summary.gap.bytes != 0 || self.omitted_images != 0).then(|| {
            summary.notice(
                self.omitted_images,
                self.omitted_image_bytes,
                self.recorded_omitted_images,
                &self.omitted_artifacts,
                self.writer,
            )
        });
        // A combined omission can span cells or workers. Preserve one owner only
        // when the retained receipts establish it; never borrow a later source.
        if self.omitted_images != 0 {
            let images = self
                .omitted_image_origin
                .filter(|_| self.attributed_omitted_images == self.omitted_images)
                .unwrap_or(ResultOrigin::Connection);
            include_origin(&mut summary.origin, images);
        }
        let marker_origin = summary.origin.unwrap_or(ResultOrigin::Connection);
        // These track wire markers only. Compaction can leave adjacent gaps
        // from different owners sharing a single marker in the rendered text.
        let mut at_gap = false;
        let mut gap_owner = None;
        let mut start = 0;
        for end in 0..=self.parts.len() {
            let source = match self.parts.get(end) {
                Some(Part::Source(source)) => source.clone(),
                None => Source::default(),
                _ => continue,
            };
            let parts = &self.parts[start..end];
            let omitted: u64 = parts
                .iter()
                .map(|part| {
                    if let Part::Gap(gap) = part {
                        gap.bytes
                    } else {
                        0
                    }
                })
                .sum();
            let mut text_marker = true;
            let status = source
                .owner
                .map_or(ResultOrigin::Call, ResultOrigin::Interval);
            for part in parts {
                let mut position = None;
                match part {
                    Part::Text(text) => {
                        // A process receipt can share its block with status
                        // text or diagnostics from a different operation.
                        projection.text(text, source.origin());
                        at_gap = false;
                    }
                    Part::Information(text) => {
                        projection.text(text, status);
                        at_gap = false;
                    }
                    Part::Notice(control) => {
                        projection.text(&control.render(), control.origin.unwrap_or(status));
                        at_gap = false;
                    }
                    Part::Gap(_) => {
                        if text_marker && (!at_gap || gap_owner != source.owner) {
                            projection.omission(&mut marker, marker_origin, source.owner);
                            at_gap = true;
                            gap_owner = source.owner;
                        } else {
                            position = Some(source.origin());
                        }
                        text_marker = false;
                    }
                    Part::Summary(summary) => {
                        let owner = summary.origin.and_then(ResultOrigin::owner);
                        if !at_gap || gap_owner != owner {
                            projection.omission(&mut marker, marker_origin, owner);
                            at_gap = true;
                            gap_owner = owner;
                        }
                    }
                    Part::Image(image) => {
                        at_gap = false;
                        if let Some(content) = &mut projection.content {
                            let owner = match image.as_ref() {
                                Content::Image {
                                    artifact: Some(artifact),
                                    ..
                                } => artifact.owner,
                                _ => source.owner,
                            };
                            projection.parts.push(crate::transcript::ResultPart {
                                block: content.len(),
                                start: 0,
                                end: 0,
                                fragment: ResultFragment::Content(
                                    owner.map_or(ResultOrigin::Call, ResultOrigin::Interval),
                                ),
                            });
                            content.push(image.as_ref().clone());
                        }
                    }
                    Part::ImageGap => {
                        if !at_gap || gap_owner != source.owner {
                            projection.omission(&mut marker, marker_origin, None);
                            at_gap = true;
                            gap_owner = source.owner;
                        }
                    }
                    Part::Boundary(origin) => {
                        position = Some(origin.unwrap_or_else(|| source.origin()));
                    }
                    Part::Source(_) => unreachable!(),
                }
                // Image-only intervals keep their position on the boundary
                // even after releasing their source. A neighboring text gap
                // still belongs to its own receipt, with or without wire text.
                if account
                    && let Some(origin) = position
                    && (marker_origin != origin || !at_gap)
                {
                    projection.record_gap(origin);
                }
            }
            if account && let Some(file) = &source.file {
                file.note_inline_omission(omitted);
            }
            start = end + 1;
        }
        if account {
            self.publish_output_records();
        }
        projection
    }
}

/// Sizing visits the same text and notices as rendering, without allocating
/// ordinary text blocks or cloning image payloads.
struct Projection {
    content: Option<Vec<Content>>,
    text_bytes: usize,
    parts: Vec<crate::transcript::ResultPart>,
}

impl Projection {
    fn omission(
        &mut self,
        marker: &mut Option<source::Marker>,
        origin: ResultOrigin,
        at: Option<Owner>,
    ) {
        let marker = marker.take();
        let shared = origin == ResultOrigin::Connection;
        if shared
            && let Some(source::Marker {
                text,
                private_paths: Some(paths),
            }) = &marker
        {
            self.text(&text[..paths.start], ResultOrigin::Connection);
            self.text(&text[paths.clone()], ResultOrigin::PrivatePath);
            self.text(&text[paths.end..], ResultOrigin::Connection);
            if self.content.is_some()
                && let Some(owner) = at
            {
                self.record_gap(ResultOrigin::Interval(owner));
            }
            return;
        }
        let fragment = match (shared, at) {
            (true, Some(owner)) => ResultFragment::OmissionAt(ResultOrigin::Interval(owner)),
            _ => ResultFragment::Content(origin),
        };
        self.fragment(marker.as_ref().map_or("\n[…]\n", |m| &m.text), fragment);
    }

    /// A zero-width range preserves a gap after retained text or an image
    /// even when the receipt's wire marker appeared earlier.
    fn record_gap(&mut self, origin: ResultOrigin) {
        if origin == ResultOrigin::Connection {
            return;
        }
        let previous = self.parts.last().expect("later gap follows its marker");
        if previous.fragment != ResultFragment::OmissionAt(origin) {
            self.parts.push(previous.gap_after(origin));
        }
    }

    fn text(&mut self, text: &str, origin: ResultOrigin) {
        self.fragment(text, ResultFragment::Content(origin));
    }

    fn fragment(&mut self, text: &str, fragment: ResultFragment) {
        self.text_bytes += text.len();
        if let Some(content) = &mut self.content {
            if text.is_empty() {
                return;
            }
            let (block, start) = if let Some(Content::Text(previous)) = content.last_mut() {
                let start = previous.len();
                previous.push_str(text);
                (content.len() - 1, start)
            } else {
                content.push(Content::Text(text.to_owned()));
                (content.len() - 1, 0)
            };
            self.parts.push(crate::transcript::ResultPart {
                block,
                start,
                end: start + text.len(),
                fragment,
            });
        }
    }
}

pub(super) fn suffix_start(text: &str, limit: usize) -> usize {
    let mut start = text.len().saturating_sub(limit);
    while !text.is_char_boundary(start) {
        start += 1;
    }
    start
}

/// Retain the two ends of dynamic control details without losing omission
/// accounting when an unclaimed response is composed and bounded again.
#[derive(Clone, Default)]
pub(super) struct Control {
    // Only a session heading belongs to its enclosing receipt. Independent
    // notices keep the origin assigned by their producer through composition.
    origin: Option<ResultOrigin>,
    evaluation_status: bool,
    head: String,
    tail: String,
    omitted: u64,
}

impl Control {
    fn new(text: String, origin: Option<ResultOrigin>) -> Self {
        let mut control = Self {
            head: text,
            origin,
            ..Self::default()
        };
        control.trim(TEXT_BYTES);
        control
    }

    fn bytes(&self) -> u64 {
        self.head.len() as u64 + self.tail.len() as u64 + self.omitted
    }

    fn marker(&self) -> String {
        if self.omitted == 0 {
            String::new()
        } else {
            format!(
                "[… omitted {} rendered UTF-8 bytes; not retained …]",
                self.omitted
            )
        }
    }

    fn render(&self) -> String {
        format!("{}{}{}", self.head, self.marker(), self.tail)
    }

    fn len(&self) -> usize {
        self.head.len() + self.marker().len() + self.tail.len()
    }

    fn ends_with_newline(&self) -> bool {
        if self.omitted == 0 {
            self.head.ends_with('\n')
        } else {
            self.tail.ends_with('\n')
        }
    }

    fn trim(&mut self, limit: usize) -> bool {
        if self.len() <= limit {
            return true;
        }
        let total = self.bytes();
        let mut omitted = total;
        loop {
            let marker = format!("[… omitted {omitted} rendered UTF-8 bytes; not retained …]");
            if marker.len() > limit {
                return false;
            }
            let budget = limit - marker.len();
            let head = utf8_prefix_length(&self.head, budget / 2);
            let tail_text = if self.omitted == 0 {
                &self.head
            } else {
                &self.tail
            };
            let tail = suffix_start(tail_text, budget - budget / 2);
            let next = total - head as u64 - (tail_text.len() - tail) as u64;
            if next == omitted {
                self.tail = tail_text[tail..].to_owned();
                // Drop the original allocation as well as its visible middle.
                self.head = self.head[..head].to_owned();
                self.omitted = omitted;
                return true;
            }
            omitted = next;
        }
    }
}
