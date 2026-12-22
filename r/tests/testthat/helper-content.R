# Planned paths can precede the writer. Validate the notice independently of
# the files and keep the preview's exact byte and content checks.
expect_bundle_notice <- function(block) {
  expect_true(S7::S7_inherits(block, ellmer::ContentText))
  notice <- block@text
  lines <- strsplit(notice, "\n", fixed = TRUE)[[1L]]
  expect_length(lines, 5L)
  prefixes <- c(
    "Planned session bundle on the Console host: ",
    "Source: ",
    "Report: "
  )
  paths <- vapply(
    seq_along(prefixes),
    function(i) {
      expect_true(startsWith(lines[[i]], prefixes[[i]]))
      jsonlite::fromJSON(substring(lines[[i]], nchar(prefixes[[i]]) + 1L))
    },
    character(1)
  )
  paths <- chartr("\\", "/", paths)
  expect_match(paths[[1L]], "/sessions/session-[0-9]{3,}$")
  expect_identical(basename(paths[[2L]]), "session.qmd")
  expect_identical(basename(paths[[3L]]), "session.md")
  expect_identical(dirname(paths[[2L]]), paths[[1L]])
  expect_identical(dirname(paths[[3L]]), paths[[1L]])
  expect_true(startsWith(lines[[4L]], "Session: "))
  expect_type(
    jsonlite::fromJSON(sub("^Session: ", "", lines[[4L]])),
    "character"
  )
  expect_identical(
    lines[[5L]],
    "Files may still be in progress or unavailable if recording fails. These paths grant no filesystem access."
  )
  invisible(paths)
}
