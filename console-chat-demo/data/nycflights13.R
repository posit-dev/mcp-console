# Regenerate data/nycflights13/*.parquet from the nycflights13 R package.
# Run from console-chat-demo/: Rscript data/nycflights13.R
stopifnot(file.exists("data/nycflights13.R"))
con <- DBI::dbConnect(duckdb::duckdb())
DBI::dbExecute(con, "SET TimeZone = 'UTC'")
dir.create("data/nycflights13", showWarnings = FALSE)
for (name in c("airlines", "airports", "flights", "planes", "weather")) {
  duckdb::duckdb_register(con, "source", getExportedValue("nycflights13", name))
  columns <- DBI::dbListFields(con, "source")
  # Keep local time for display and UTC for joins across the fall clock change.
  if ("time_hour" %in% columns) {
    columns[columns == "time_hour"] <-
      "timezone('America/New_York', time_hour::TIMESTAMPTZ) AS time_hour"
    columns <- c(
      columns,
      "timezone('UTC', time_hour::TIMESTAMPTZ) AS time_hour_utc"
    )
  }
  DBI::dbExecute(
    con,
    sprintf(
      "COPY (SELECT %s FROM source) TO 'data/nycflights13/%s.parquet'
       (FORMAT parquet, COMPRESSION zstd, COMPRESSION_LEVEL 19)",
      paste(columns, collapse = ", "),
      name
    )
  )
  duckdb::duckdb_unregister(con, "source")
}
DBI::dbDisconnect(con)
