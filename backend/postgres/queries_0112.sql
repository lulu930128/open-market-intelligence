-- PostgreSQL helpers for JSON stored in existing text columns. Read-only,
-- invoker privileges. No evaluation of dynamic SQL or caller-defined functions.
CREATE FUNCTION omi.omi_json_at(document text, path text) RETURNS jsonb
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT jsonb_path_query_first(document::jsonb, ('strict ' || path)::jsonpath, '{}'::jsonb, true)
$$;

CREATE FUNCTION json_extract(document text, path text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT omi.omi_json_at(document,path) #>> '{}'
$$;

CREATE FUNCTION json_extract(document text, first_path text, second_path text, VARIADIC additional text[])
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT jsonb_agg(omi.omi_json_at(document,p) ORDER BY ordinal)::text
    FROM unnest(ARRAY[first_path,second_path] || additional) WITH ORDINALITY AS keys(p,ordinal)
$$;

CREATE FUNCTION json_extract(document text, first_path text, second_path text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT jsonb_build_array(omi.omi_json_at(document,first_path),omi.omi_json_at(document,second_path))::text
$$;

CREATE FUNCTION omi_json_integer(document text, path text) RETURNS bigint
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT CASE jsonb_typeof(v)
        WHEN 'boolean' THEN (v::boolean)::int
        WHEN 'number' THEN CASE WHEN v::text ~ '^-?[0-9]+$' THEN v::text::bigint END
    END FROM (SELECT omi.omi_json_at(document,path) v) AS field
$$;

CREATE FUNCTION json_type(document text, path text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT CASE jsonb_typeof(v)
        WHEN 'boolean' THEN v::text
        WHEN 'string' THEN 'text'
        WHEN 'number' THEN CASE WHEN v::text ~ '^-?[0-9]+$' THEN 'integer' ELSE 'real' END
        ELSE jsonb_typeof(v)
    END FROM (SELECT omi.omi_json_at(document,path) v) AS field
$$;

CREATE FUNCTION json_valid(document text) RETURNS integer
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT (document IS JSON)::integer
$$;

CREATE FUNCTION json_array_length(document text, path text) RETURNS integer
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT CASE WHEN v IS NULL THEN NULL WHEN jsonb_typeof(v)='array' THEN jsonb_array_length(v) ELSE 0 END
    FROM (SELECT omi.omi_json_at(document,path) v) AS field
$$;

CREATE FUNCTION json_each(document text, path text DEFAULT '$') RETURNS TABLE(key text,value text)
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    WITH field AS (SELECT omi.omi_json_at(document,path) v)
    SELECT e.key,e.value FROM field,
        jsonb_each_text(CASE WHEN jsonb_typeof(v)='object' THEN v ELSE '{}'::jsonb END) e
    UNION ALL
    SELECT (n-1)::text,a.value FROM field,
        jsonb_array_elements_text(CASE WHEN jsonb_typeof(v)='array' THEN v ELSE '[]'::jsonb END)
        WITH ORDINALITY AS a(value,n)
$$;

CREATE FUNCTION instr(haystack text, needle text) RETURNS integer
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$ SELECT strpos(haystack,needle) $$;

CREATE FUNCTION omi.julianday(stamp timestamptz) RETURNS double precision
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT extract(epoch FROM stamp)::double precision / 86400 + 2440587.5
$$;

CREATE FUNCTION omi.julianday(stamp text) RETURNS double precision
LANGUAGE sql STABLE STRICT PARALLEL SAFE AS $$
    SELECT CASE WHEN pg_input_is_valid(stamp,'timestamptz') THEN omi.julianday(stamp::timestamptz) END
$$;

CREATE FUNCTION omi.json_set(document text, path text, field json) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT jsonb_set(document::jsonb,string_to_array(substr(path,3),'.'),field::jsonb)::text
$$;

CREATE FUNCTION omi.json_set(document text, path text, field integer) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT omi.json_set(document,path,to_json(field))
$$;

CREATE FUNCTION omi.json_set(document text, path text, field text, next_path text, next_field json)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT omi.json_set(omi.json_set(document,path,to_json(field)),next_path,next_field)
$$;

CREATE FUNCTION omi.json_patch(document text, patch text) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    result jsonb := document::jsonb;
    change jsonb := patch::jsonb;
    item record;
BEGIN
    IF jsonb_typeof(change) <> 'object' THEN RETURN change::text; END IF;
    IF jsonb_typeof(result) <> 'object' THEN result := '{}'::jsonb; END IF;
    FOR item IN SELECT * FROM jsonb_each(change) LOOP
        IF item.value = 'null'::jsonb THEN
            result := result - item.key;
        ELSE
            result := jsonb_set(result,ARRAY[item.key],
                omi.json_patch(coalesce((result -> item.key)::text,'null'),item.value::text)::jsonb);
        END IF;
    END LOOP;
    RETURN result::text;
END $$;
