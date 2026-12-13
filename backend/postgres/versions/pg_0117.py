"""Reserve the published business tables and identity sequences for owned restart."""
from alembic import op

revision = "pg_0117"
down_revision = "pg_0116"
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    conn.exec_driver_sql("""CREATE FUNCTION omi_release.reserve_main_writer(expected uuid)
        RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $body$
        DECLARE obj record;
        BEGIN
          LOCK TABLE omi_release.main_publication IN SHARE MODE NOWAIT;
          IF NOT EXISTS (SELECT FROM omi_release.main_publication p
              WHERE p.publication_id=expected AND p.writer_oid=session_user::regrole::oid
                AND p.database_oid=(SELECT oid FROM pg_database WHERE datname=current_database())
                AND p.schema_oid='omi'::regnamespace::oid
                AND p.system_identifier=(SELECT system_identifier FROM pg_control_system())) THEN
            RAISE EXCEPTION 'POSTGRESQL_PUBLICATION_NOT_ATTESTED';
          END IF;
          IF NOT pg_try_advisory_xact_lock(5197129,112) THEN
            RAISE EXCEPTION 'POSTGRESQL_MIGRATION_ACTIVE';
          END IF;
          FOR obj IN SELECT relname,relkind,pg_get_userbyid(relowner) AS owner FROM pg_class
              WHERE relnamespace='omi'::regnamespace AND relkind IN ('r','p','S') ORDER BY oid LOOP
            IF obj.relkind='S' THEN
              -- The existing owner is unchanged. The native sequence DDL lock
              -- also excludes direct nextval/setval until the transaction ends.
              EXECUTE 'ALTER SEQUENCE omi.' || quote_ident(obj.relname) || ' OWNER TO ' || quote_ident(obj.owner);
            ELSE
              EXECUTE 'LOCK TABLE omi.' || quote_ident(obj.relname) || ' IN SHARE MODE NOWAIT';
            END IF;
          END LOOP;
          IF EXISTS(SELECT FROM pg_class c WHERE c.relnamespace='omi'::regnamespace
              AND c.relkind IN ('r','p','S') AND NOT EXISTS(SELECT FROM pg_locks l
              WHERE l.pid=pg_backend_pid() AND l.relation=c.oid AND l.granted
                AND (l.mode='AccessExclusiveLock' OR (c.relkind<>'S' AND l.mode='ShareLock')))) THEN
            RAISE EXCEPTION 'POSTGRESQL_NATIVE_LOCKS_UNVERIFIED';
          END IF;
          RETURN txid_current();
        END $body$""")
    conn.exec_driver_sql("REVOKE ALL ON FUNCTION omi_release.reserve_main_writer(uuid) FROM PUBLIC")


def downgrade():
    conn = op.get_bind()
    if conn.exec_driver_sql("SELECT EXISTS(SELECT FROM omi_release.main_publication)").scalar_one():
        raise RuntimeError("Cannot remove the writer reservation for a published database")
    conn.exec_driver_sql("DROP FUNCTION omi_release.reserve_main_writer(uuid)")
