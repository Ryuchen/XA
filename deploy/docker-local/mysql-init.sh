# Sourced by the official MySQL entry point on an empty volume.
case "$XA_DB_PASSWORD" in ""|*[!0-9a-f]*) mysql_error 'Invalid generated XA MySQL password' ;; esac
case "$XA_DB_SCOPE" in
  control) xa_database=xa_test_docker_control ;;
  shenglang) xa_database=xa_test_docker_shenglang ;;
  xinan) xa_database=xa_test_docker_xinan ;;
  tests) xa_database= ;;
  *) mysql_error 'Unknown XA MySQL scope' ;;
esac

if [ -n "$xa_database" ]; then
  docker_process_sql <<SQL
CREATE USER 'xa_dev'@'%' IDENTIFIED BY '$XA_DB_PASSWORD';
GRANT ALL PRIVILEGES ON \`$xa_database\`.* TO 'xa_dev'@'%';
SQL
  case "$XA_DB_SCOPE" in
    shenglang|xinan)
      docker_process_sql <<'SQL'
GRANT SELECT ON performance_schema.threads TO 'xa_dev'@'%';
GRANT SELECT ON performance_schema.events_transactions_current TO 'xa_dev'@'%';
SQL
      ;;
  esac
else
  docker_process_sql <<SQL
CREATE USER 'xa_test_docker'@'%' IDENTIFIED BY '$XA_DB_PASSWORD';
CREATE DATABASE xa_test_stores_a_20261104 CHARACTER SET utf8mb4;
CREATE DATABASE xa_test_stores_b_20261104 CHARACTER SET utf8mb4;
CREATE DATABASE xa_test_docker_regression_control CHARACTER SET utf8mb4;
GRANT ALL PRIVILEGES ON \`xa_test_docker_release\`.* TO 'xa_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_xa_test_docker_release\`.* TO 'xa_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_xa_test_stores_a_20261104\`.* TO 'xa_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_xa_test_stores_b_20261104\`.* TO 'xa_test_docker'@'%';
GRANT ALL PRIVILEGES ON \`test_xa_test_docker_regression_control\`.* TO 'xa_test_docker'@'%';
GRANT SELECT ON performance_schema.data_lock_waits TO 'xa_test_docker'@'%';
GRANT SELECT ON performance_schema.data_locks TO 'xa_test_docker'@'%';
GRANT SELECT ON performance_schema.threads TO 'xa_test_docker'@'%';
GRANT SELECT ON performance_schema.events_transactions_current TO 'xa_test_docker'@'%';
SQL
fi
