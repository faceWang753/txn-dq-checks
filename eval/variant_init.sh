# Run by the postgres image on first start, after the numbered .sql files.
# Builds txn_dq_b, the hidden copy the grader also checks answers on: same schema and
# seed as txn_dq, then eval/variant.sql.
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -c "CREATE DATABASE txn_dq_b"
psql -v ON_ERROR_STOP=1 -U postgres -d txn_dq_b \
     -f /docker-entrypoint-initdb.d/01_schema.sql \
     -f /docker-entrypoint-initdb.d/02_seed.sql \
     -f /work/eval/variant.sql
