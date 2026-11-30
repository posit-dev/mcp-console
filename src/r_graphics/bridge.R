base::local(
  {
    active <- FALSE
    devices <- list()
    # User devices can retain a managed filename template across cells.
    device_counter <- 0L
    directory <- file.path(tempdir(), "mcp-console-plots")

    positive_option <- function(name, default) {
      value <- getOption(name)
      if (is.null(value)) {
        return(default)
      }
      if (
        !is.numeric(value) ||
          length(value) != 1L ||
          !is.finite(value) ||
          value <= 0
      ) {
        stop(name, " must be one positive finite number")
      }
      as.numeric(value)
    }

    managed_device <- function(...) {
      if (!active) {
        stop("managed plot device opened outside an R evaluation")
      }
      if (!dir.exists(directory) && !dir.create(directory, mode = "0700")) {
        stop("failed to create managed plot directory")
      }

      width <- positive_option("console.plot.width_in", 800 / 96)
      height <- positive_option("console.plot.height_in", 600 / 96)
      dpi <- positive_option("console.plot.dpi", 96)
      device_counter <<- device_counter + 1L
      filename <- sprintf("device-%06d-page-%%06d.png", device_counter)
      # png() interprets percent escapes in the entire filename template.
      png_directory <- gsub("%", "%%", directory, fixed = TRUE)
      open_devices <- grDevices::dev.list()
      grDevices::png(
        filename = file.path(png_directory, filename),
        width = width,
        height = height,
        units = "in",
        res = dpi
      )

      device <- as.integer(grDevices::dev.cur())
      if (device == 1L || device %in% open_devices) {
        stop("managed plot device did not open", call. = FALSE)
      }
      devices[[length(devices) + 1L]] <<- list(
        device = device,
        id = device_counter
      )
      # The native callback opens the resulting file using the literal directory.
      path <- file.path(directory, filename)
      invisible(.Call("mcp_console_plot_started", path, device_counter))
    }

    begin <- function() {
      stopifnot(!active, length(devices) == 0L)
      active <<- TRUE
      invisible(0L)
    }

    finish <- function() {
      stopifnot(active)
      active <<- FALSE
      opened <- rev(devices)
      devices <<- list()
      for (device in opened) {
        # The native close callback retires this registration even if a user
        # device immediately reuses both its number and filename template.
        if (.Call("mcp_console_plot_is_open", device$id)) {
          grDevices::dev.off(which = device$device)
        }
      }
      length(opened)
    }

    options(device = managed_device)
    environment()
  },
  envir = base::new.env(parent = base::baseenv())
)
