"""Value quoting for the shared Scientific SQLite HTTP client."""


def sql(value):
    return "'" + str(value).replace("'", "''") + "'" if value is not None else 'NULL'
