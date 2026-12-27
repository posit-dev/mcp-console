base::local(
  {
    namespace <- NULL
    globals <- NULL
    selected <- NULL
    inspected <- NULL
    selection_callback <- NULL
    initializing <- FALSE
    attachment_error <- NULL
    startup_error <- NULL

    inspection_error <- function(error) {
      class(error) <- c("console_python_inspection_error", class(error))
      stop(error)
    }

    same_python_selection <- function(requested, running) {
      requested <- reticulate:::normalize_python_path(requested)$path
      # Virtualenv executables can link to the same base binary. Compare their
      # containing directories too, while allowing aliases within one bin directory.
      identical(
        normalizePath(dirname(requested), mustWork = FALSE),
        normalizePath(dirname(running), mustWork = FALSE)
      ) &&
        identical(
          normalizePath(requested, mustWork = FALSE),
          normalizePath(running, mustWork = FALSE)
        )
    }

    # Validate before attaching to a profile's live Python or loading a
    # selected library. Neither can be replaced once Console adopts it.
    selection_error <- function(config) {
      if (is.null(config)) {
        message <- "Installation of Python not found, Python bindings not loaded."
      } else if (reticulate:::is_incompatible_arch(config)) {
        message <- sprintf(
          "Python at '%s' (%s) is incompatible with this build of R (%s).",
          config$python,
          paste(c(config$platform, config$architecture), collapse = ", "),
          R.version$arch
        )
      } else if (config$version < numeric_version("3.10")) {
        return(paste0(
          "MCP Console requires Python 3.10 or later; selected ",
          "interpreter reports Python ",
          as.character(config$version)
        ))
      } else {
        return(NULL)
      }
      paste0(
        message,
        '\nSee the Python "Order of Discovery" here: ',
        'https://rstudio.github.io/reticulate/articles/versions.html#order-of-discovery.'
      )
    }

    select_python <- function(
      required_module = NULL,
      use_environment = NULL,
      run_before_initialized = FALSE,
      optional = FALSE
    ) {
      if (is.null(namespace)) {
        asNamespace("reticulate")
      }
      running <- .Call("mcp_console_running_python")
      if (!is.null(running)) {
        identity <- jsonlite::fromJSON(running)
        # use_python() checks new requests against the running interpreter.
        # Reticulate retains even requests that lost to the launch selection.
        # Only resolve a changed environment hint here, since cwd or PATH
        # may have changed since the interpreter started.
        if (!.Call("mcp_console_python_environment_selection_unchanged")) {
          requested <- Sys.getenv("RETICULATE_PYTHON")
          if (
            nzchar(requested) &&
              (requested == "managed" ||
                !same_python_selection(requested, identity$embedding$python))
          ) {
            stop(
              "Python is already initialized with another selection; restart required",
              call. = FALSE
            )
          }
        }
        inspected <<- running
        # An R selection retains discovery details such as the forcing
        # request and required module. Only a different live environment
        # needs a new configuration.
        if (!identical(selected$python, identity$embedding$python)) {
          selected <<- state$conversion_config(identity)
        }
        return(selected)
      }

      if (!is.null(selected)) {
        return(selected)
      }
      if (reticulate:::is_python_initialized()) {
        # A startup package may have initialized Python before this adapter
        # existed. Its running identity takes precedence over selection hints;
        # do not rediscover an executable or rerun environment activation.
        config <- globals$py_config
        sys <- reticulate::import("sys", convert = TRUE)
        platform <- config[["platform"]]
        if (is.null(platform)) {
          # Older reticulate did not record the platform. Ask the same Python
          # executable with workspace imports and site startup disabled.
          probe <- shQuote("import sysconfig; print(sysconfig.get_platform())")
          platform <- system2(
            sys$executable,
            c("-I", "-S", "-c", probe),
            stdout = TRUE
          )
          if (
            !is.null(attr(platform, "status")) ||
              length(platform) != 1L ||
              !nzchar(platform)
          ) {
            stop(
              "Could not determine the platform of Python at ",
              sys$executable,
              call. = FALSE
            )
          }
        }
        inspected <<- jsonlite::toJSON(
          list(
            embedding = list(
              python = sys$executable,
              libpython = config$libpython,
              python_home = config$pythonhome
            ),
            platform = platform,
            prefix = sys$prefix,
            exec_prefix = sys$exec_prefix,
            base_prefix = sys$base_prefix,
            base_exec_prefix = sys$base_exec_prefix,
            metadata = list(
              base_executable = sys$`_base_executable`,
              pythonpath = paste(sys$path, collapse = .Platform$path.sep),
              version = gsub("\n", " ", sys$version, fixed = TRUE),
              version_number = as.character(config$version),
              architecture = config$architecture,
              conda = isTRUE(as.logical(config$conda)),
              numpy = if (is.null(config$numpy)) {
                NULL
              } else {
                list(
                  path = config$numpy$path,
                  version = as.character(config$numpy$version)
                )
              }
            )
          ),
          auto_unbox = TRUE,
          null = "null"
        )
        selected <<- config
        return(selected)
      }
      if (run_before_initialized) {
        callback <- getOption("reticulate.python.beforeInitialized")
        if (is.function(callback)) {
          was_initializing <- initializing
          initializing <<- TRUE
          on.exit(initializing <<- was_initializing, add = TRUE)
          callback()
          # A callback can replace itself. Preserve the resulting option,
          # but suppress it for this selection's later reticulate attachment.
          selection_callback <<- getOption(
            "reticulate.python.beforeInitialized"
          )
        }
        if (!is.null(required_module)) {
          # Preserve reticulate's callback -> registration -> discovery order
          # and the priority of previously registered delayed imports.
          reticulate:::register_delay_load_import(required_module)
          required_module <- NULL
        }
      }

      # Resolve the current managed declaration, including py_require() in
      # callbacks, through the host. A profile's RETICULATE_PYTHON cannot select
      # another environment for an already prepared session.
      if (!is.na(state$managed)) {
        state$requirements_adapter$resolve()
      }
      captured <- tryCatch(
        .Call("mcp_console_captured_python"),
        error = inspection_error
      )
      if (
        is.null(required_module) && length(globals$delay_load_imports$module)
      ) {
        required_module <- globals$delay_load_imports$module[[1L]]
      }
      if (!is.null(required_module)) {
        components <- strsplit(required_module, ".", fixed = TRUE)
        required_module <- components[[1L]][[1L]]
      }
      config <- if (!is.null(captured)) {
        # Retain the discovery request without probing a second interpreter.
        config <- state$conversion_config(jsonlite::fromJSON(captured))
        config$forced <- if (is.na(state$managed)) {
          "RETICULATE_PYTHON"
        } else {
          "py_require()"
        }
        config$required_module <- required_module
        config
      } else {
        # Preserve the call name in R's discovery error diagnostics.
        py_discover_config <- reticulate:::py_discover_config
        local({
          previous_options <- options(reticulate.python.initializing = TRUE)
          on.exit(options(previous_options), add = TRUE)
          py_discover_config(required_module, use_environment)
        })
      }
      if (is.null(config) && optional) {
        return(FALSE)
      }
      error <- selection_error(config)
      if (!is.null(error)) {
        stop(error, call. = FALSE)
      }
      if (is.null(captured)) {
        # Preserve reticulate's discovery metadata. Console owns the embedding
        # fields for both native startup and reticulate's later attachment.
        captured <- tryCatch(
          .Call("mcp_console_inspect_python", config$python),
          error = inspection_error
        )
        identity <- jsonlite::fromJSON(captured)
        embedding <- identity$embedding
        config$platform <- identity$platform
        config$python <- embedding$python
        config$executable <- embedding$python
        config$libpython <- embedding$libpython
        config$pythonhome <- embedding$python_home
      }
      inspected <<- captured
      selected <<- config
      config
    }

    cancel_selection <- function() {
      # Only called before CPython starts. Selection has no process mutations.
      inspected <<- NULL
      selected <<- NULL
      selection_callback <<- NULL
      invisible()
    }

    state$selected_python <- function(optional = FALSE) {
      if (is.null(namespace)) {
        # Native R startup can load CPython before Console sees reticulate.
        # Without a compatible adapter we cannot register its identity or
        # safely load the selected interpreter alongside it.
        if (
          reticulate::py_available(initialize = FALSE) &&
            is.null(.Call("mcp_console_running_python"))
        ) {
          if (optional) {
            return("null")
          }
          message("Error: ", startup_error)
          return("")
        }
        return("adapter_unavailable")
      }
      # Extend a fresh selection's cleanup through serialization. A cached
      # selection may already belong to a running interpreter.
      pending <- is.null(selected) &&
        !reticulate::py_available(initialize = FALSE)
      on.exit(if (pending) cancel_selection(), add = TRUE)
      config <- tryCatch(
        select_python(run_before_initialized = TRUE, optional = optional),
        error = function(error) {
          # Any pre-start selection failure can be corrected in the same R
          # session. Keep interrupts and errors attaching to a live Python
          # on their existing paths.
          if (!pending || !is.null(.Call("mcp_console_running_python"))) {
            stop(error)
          }
          message("Error: ", conditionMessage(error))
          NULL
        }
      )
      if (identical(config, FALSE)) {
        return("null")
      }
      # The current cell failed. A later cell can retry in the same worker.
      if (is.null(config)) {
        return("")
      }
      result <- inspected
      pending <- FALSE
      result
    }
    state$cancel_python_selection <- function() {
      cancel_selection()
      0L
    }

    state$attachment_in_progress <- function() as.integer(initializing)

    finish_python_initialization <- function() {
      invisible(.Call("mcp_console_finish_python_initialization"))
    }

    install_console_services <- function() {
      invisible(.Call(
        "mcp_console_install_python_services",
        reticulate::py_config()$libpython
      ))
    }

    attach_python <- function(config) {
      numpy_load_error <- tryCatch(
        {
          if (is.null(config$numpy) || config$numpy$version < "1.6") {
            "installation of Numpy >= 1.6 not found"
          } else {
            ""
          }
        },
        error = function(error) "<unknown>"
      )
      # Console owns CPython's environment. Reticulate attaches conversion
      # and callbacks without activating or changing the running interpreter.
      arguments <- list(
        python = config$python,
        libpython = config$libpython,
        pythonhome = config$pythonhome,
        virtualenv_activate = "",
        python_minor_version = config$version$minor,
        interactive = interactive(),
        numpy_load_error = numpy_load_error
      )
      py_initialize <- reticulate:::py_initialize
      # Reticulate dropped this argument when it removed Python 2 support.
      if ("python_major_version" %in% names(formals(py_initialize))) {
        arguments$python_major_version <- config$version$major
      }
      do.call(py_initialize, arguments)

      # Reticulate owns conversion, cross-language calls, and event integration.
      reg.finalizer(
        globals,
        function(environment) {
          try(reticulate:::py_allow_threads_impl(FALSE))
          if (
            tolower(Sys.getenv("RETICULATE_ENABLE_PYTHON_FINALIZER")) %in%
              c("true", "1", "yes")
          ) {
            reticulate:::py_finalize()
          }
        },
        onexit = TRUE
      )
      config$available <- TRUE
      # Declaration diagnostics are reticulate compatibility, not selection
      # or activation. Preserve its opt-out and warning behavior.
      if (nzchar(config$virtualenv)) {
        check_packages <- tolower(Sys.getenv(
          "RETICULATE_CHECK_REQUIRED_PACKAGES",
          "true"
        )) %in%
          c("true", "1", "yes")
        if (check_packages) {
          tryCatch(
            reticulate:::check_virtualenv_required_packages(config),
            error = function(error) invisible()
          )
        }
      }
      config
    }

    prepare_python <- function(required_module = NULL) {
      config <- select_python(required_module, run_before_initialized = TRUE)
      invisible(.Call(
        "mcp_console_initialize_python",
        inspected,
        system.file("python", package = "reticulate")
      ))
      on.exit(finish_python_initialization(), add = TRUE)
      completed <- .Call(
        "mcp_console_setup_python_runtime",
        config$libpython,
        !is.na(state$managed)
      )
      if (is.null(completed)) {
        # Retirement has no retained exception. Unwind the waiting R call.
        invokeRestart("abort")
      }
      state$pending_python_setup <- if (completed) "refresh" else "error"
      invisible()
    }

    initialize_python <- function(
      required_module = NULL,
      use_environment = NULL
    ) {
      config <- select_python(required_module, use_environment)
      invisible(.Call(
        "mcp_console_initialize_python",
        inspected,
        system.file("python", package = "reticulate")
      ))
      if (
        .Call("mcp_console_python_runtime_is_configured") ||
          .Call("mcp_console_python_setup_in_progress")
      ) {
        live <- state$conversion_config(jsonlite::fromJSON(inspected))
        config[c("pythonpath", "numpy")] <- live[c("pythonpath", "numpy")]
      } else if (identical(state$pending_python_setup, "error")) {
        # Attach only to rethrow the retained error through reticulate. Failed
        # startup must not import NumPy before the user's site hooks complete.
        config$numpy <- NULL
      }
      selected <<- config
      # Reticulate publishes .globals$py_config only after this returns, so
      # unfinished attachment remains eligible for its existing retry path.
      attach_python(config)
    }

    install_python_initializer <- function(...) {
      candidate <- asNamespace("reticulate")
      replace_binding <- function(name, value) {
        if (bindingIsLocked(name, candidate)) {
          unlockBinding(name, candidate)
          on.exit(lockBinding(name, candidate))
        }
        if (bindingIsActive(name, candidate)) {
          makeActiveBinding(name, value, candidate)
        } else {
          assign(name, value, envir = candidate)
        }
      }
      # Check both installers' targets before installing either adapter,
      # including when native startup loaded reticulate.
      hooks <- c(
        "py",
        "initialize_python",
        "ensure_python_initialized",
        "use_python",
        "py_inject_r",
        "py_inject_hooks",
        "install_interrupt_handlers"
      )
      if (!is.na(state$managed)) {
        hooks <- c(
          hooks,
          "uv_get_or_create_env",
          "resolve_python_version",
          "py_reqs_transition"
        )
      }
      bindings <- names(candidate)
      evaluation_helpers <- intersect(
        c("py_eval_impl", "py_run_string_impl"),
        bindings
      )
      compatible <- all(hooks %in% bindings) && bindingIsActive("py", candidate)
      if (!compatible) {
        bridge_error <- "installed reticulate lacks the hooks required for this R/Python bridge"
        startup_error <<- paste0(
          "R startup initialized Python with an incompatible version of reticulate. ",
          "Restart without initializing Python in R startup."
        )
      } else if (candidate$is_python_initialized()) {
        # Keep R usable, but reject both bridge and cell access to an
        # incompatible interpreter before installing any Python services.
        bridge_error <- selection_error(candidate$.globals$py_config)
        startup_error <<- bridge_error
        compatible <- is.null(bridge_error)
      }
      if (!is.na(state$managed)) {
        state$install_managed_python(replace_binding, compatible)
      }
      if (!compatible) {
        unavailable <- function(...) {
          stop(bridge_error, call. = FALSE)
        }
        # Native startup can initialize Python before these hooks run. The
        # evaluation helpers then skip the initialization check.
        calls <- c("ensure_python_initialized", evaluation_helpers)
        for (name in intersect(calls, bindings)) {
          replace_binding(name, unavailable)
        }
        # Even a saved r proxy resolves its environment before evaluating or
        # assigning. Return a Python error directly through reticulate's callback
        # restart. Converting an R condition would reenter the disabled bridge.
        if ("py_resolve_envir" %in% bindings) {
          replace_binding("py_resolve_envir", function() {
            invokeRestart("raise_py_exception", bridge_error)
          })
        }
        # library() reads py to check for conflicts. Reject all three forms
        # of indexing so assignment cannot create an unrelated R list.
        if ("py" %in% bindings && bindingIsActive("py", candidate)) {
          proxy <- structure(list(), class = "mcp_console_unavailable_py")
          for (op in c("$", "$<-", "[", "[<-", "[[", "[[<-")) {
            registerS3method(op, class(proxy), unavailable, envir = baseenv())
          }
          replace_binding("py", function() proxy)
        }
        return(invisible())
      }
      namespace <<- candidate
      globals <<- get(".globals", envir = namespace)
      if (
        .Platform$OS.type == "windows" &&
          exists("current_python_arch", envir = namespace, inherits = FALSE) &&
          namespace$current_python_arch() == "Unknown"
      ) {
        # Reticulate 1.47 infers pointer width from R's subarchitecture suffix,
        # which is empty on native Windows ARM64. Mixed x64/ARM64 installations
        # must select a native Python explicitly with this reticulate version.
        # Newer reticulate checks the build platform and has no such helper.
        replace_binding("current_python_arch", function() {
          paste0(.Machine$sizeof.pointer * 8L, "bit")
        })
      }
      replace_binding("initialize_python", initialize_python)
      original_ensure_initialized <- get(
        "ensure_python_initialized",
        envir = namespace
      )
      replace_binding(
        "ensure_python_initialized",
        function(required_module = NULL) {
          was_initializing <- initializing
          initializing <<- TRUE
          on.exit(initializing <<- was_initializing, add = TRUE)
          if (
            is.null(globals$py_config) &&
              !.Call("mcp_console_python_setup_in_progress")
          ) {
            # A nested site callback can finish conversion before shared
            # setup returns. An interrupt here leaves that attachment intact.
            prepare_python(required_module)
            required_module <- NULL
          }
          # Site code can catch a nested attachment failure. The waiting
          # call must honor it just like any later user of the bridge.
          if (!is.null(attachment_error)) {
            stop(attachment_error, call. = FALSE)
          }
          attached <- !is.null(globals$py_config)
          completed <- FALSE
          on.exit(
            {
              # Only a failed attachment that published py_config can
              # leave arbitrary partial hook effects.
              if (!completed && !attached && !is.null(globals$py_config)) {
                attachment_error <<- "R/Python attachment is incomplete; restart required"
              }
            },
            add = TRUE
          )
          callback <- getOption("reticulate.python.beforeInitialized")
          if (
            !is.null(selection_callback) &&
              identical(callback, selection_callback) &&
              !is.null(.Call("mcp_console_running_python"))
          ) {
            options(reticulate.python.beforeInitialized = NULL)
            on.exit(
              {
                if (is.null(getOption("reticulate.python.beforeInitialized"))) {
                  options(reticulate.python.beforeInitialized = callback)
                }
              },
              add = TRUE
            )
          }
          result <- original_ensure_initialized(required_module)
          if (
            !is.null(state$pending_python_setup) &&
              !state$initialize_python_runtime()
          ) {
            invokeRestart("abort")
          }
          completed <- TRUE
          # Reticulate runs its own callbacks after native setup. Retirement
          # can deliver EOF to one of them before the waiting R call resumes.
          if (!attached && .Call("mcp_console_is_shutting_down")) {
            invokeRestart("abort")
          }
          invisible(result)
        }
      )
      # Once conversion is attached the native evaluation helpers bypass
      # ensure_python_initialized(). A site callback can attach it before
      # setup finishes, including when the outer setup is interrupted.
      ensure_setup <- function() {
        if (
          !is.null(attachment_error) ||
            (!initializing && !is.null(state$pending_python_setup))
        ) {
          namespace$ensure_python_initialized()
        }
      }
      for (name in evaluation_helpers) {
        # Keep the original call frame for reticulate's error diagnostics.
        helper <- namespace[[name]]
        body(helper) <- bquote({
          .(ensure_setup)()
          .(body(helper))
        })
        replace_binding(name, helper)
      }
      original_py <- activeBindingFunction("py", namespace)
      lazy_main <- NULL
      replace_binding("py", function() {
        if (!is.null(globals$py_config)) {
          namespace$ensure_python_initialized()
          return(original_py())
        }
        # Initialization hooks retain reticulate's previous NULL behavior.
        if (initializing) {
          return(NULL)
        }
        # Package conflict checks read active bindings. A delayed module
        # attaches only on attribute access, through reticulate's own proxy.
        if (is.null(lazy_main)) {
          lazy_main <<- namespace$import_main(delay_load = TRUE)
        }
        lazy_main
      })
      original_use_python <- get("use_python", envir = namespace)
      replace_binding("use_python", function(python, required = NULL) {
        running <- .Call("mcp_console_running_python")
        if (!is.null(running) && !identical(required, FALSE)) {
          identity <- jsonlite::fromJSON(running)
          if (!same_python_selection(python, identity$embedding$python)) {
            stop(
              "Python is already initialized with another selection; restart required",
              call. = FALSE
            )
          }
        }
        original_use_python(python, required)
      })
      original_inject_r <- namespace$py_inject_r
      new_r_module <- function() {
        # Reticulate creates and deletes class R(object) in __main__. Run
        # its injector in a private module so tracing and background threads
        # never see temporary bindings or lose writes to the live workspace.
        module <- reticulate::import("types", convert = FALSE)$ModuleType(
          "__main__"
        )
        builtins <- reticulate::import_builtins(convert = FALSE)
        inject <- original_inject_r
        environment(inject) <- list2env(
          list(
            import_main = function(convert) module,
            # A hook can retain r before a later hook fails. Both getters
            # and setters resolve the environment before touching R state.
            py_resolve_envir = function() {
              if (!is.null(attachment_error)) {
                invokeRestart("raise_py_exception", attachment_error)
              }
              namespace$py_resolve_envir()
            },
            py_run_string = function(code) {
              builtins$exec(code, module$`__dict__`)
            }
          ),
          parent = namespace
        )
        inject()
        module
      }
      replace_binding("py_inject_r", function() {
        # Reticulate repeats this for every Python chunk in a knitr document.
        if (is.null(state$r_module)) {
          state$r_module <- new_r_module()
        }
        # Discard setdefault's result in Python. Even with convert = FALSE,
        # reticulate would inspect the signature of an existing function.
        reticulate::import_builtins(convert = FALSE)$exec(
          "__import__('__main__').__dict__.setdefault('r', r)",
          state$r_module$`__dict__`
        )
        TRUE
      })
      original_inject_hooks <- get("py_inject_hooks", envir = namespace)
      inject_hooks <- function() {
        original_inject_hooks()
        # Install after reticulate's input hook, including R-first startup.
        install_console_services()
        state$install_bridge_services(globals)
      }
      replace_binding("py_inject_hooks", inject_hooks)
      # Reticulate reinstalls its interrupt handler after injecting hooks.
      replace_binding("install_interrupt_handlers", install_console_services)

      if (reticulate:::is_python_initialized()) {
        select_python()
        invisible(.Call(
          "mcp_console_initialize_python",
          inspected,
          system.file("python", package = "reticulate")
        ))
        finish_python_initialization()
        install_console_services()
        # Native R startup may already have shadowed reticulate's r.
        namespace$py_inject_r()
        state$install_bridge_services(globals)
      }
      # Already-live interpreters need their retained identity registered
      # before the bridge's eager initialization hook enters common setup.
      state$install_python_hooks()
      invisible()
    }

    setHook(
      packageEvent("reticulate", "onLoad"),
      install_python_initializer,
      action = "append"
    )
    if ("reticulate" %in% loadedNamespaces()) {
      install_python_initializer()
    }
    invisible()
  },
  envir = base::new.env(parent = environment())
)
