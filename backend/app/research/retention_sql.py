"""Bind the retention owner's positional statements to its current transaction."""
from sqlalchemy import text


class RetentionSQL:
    def __init__(self, connection):
        self.connection = connection
        self.postgres = connection.dialect.name == "postgresql"

    def execute(self, statement, parameters=()):
        if not self.postgres:
            return self.connection.exec_driver_sql(statement, tuple(parameters))
        # Only internal retention queries use this entry point. Each question
        # mark is a value placeholder; never substitute a parameter into SQL.
        parts = statement.split("?")
        if len(parts) != len(parameters) + 1:
            raise ValueError("Retention statement parameter mismatch")
        compiled = parts[0] + "".join(f":p{i}" + part for i, part in enumerate(parts[1:]))
        return self.connection.execute(text(compiled), {f"p{i}": value for i,value in enumerate(parameters)})

    def executemany(self, statement, parameters):
        rows = [tuple(row) for row in parameters]
        if rows:
            sql = statement.replace("?", "%s") if self.postgres else statement
            return self.connection.exec_driver_sql(sql, rows)

    def index_hint(self, name):
        return "" if self.postgres else "INDEXED BY " + name
