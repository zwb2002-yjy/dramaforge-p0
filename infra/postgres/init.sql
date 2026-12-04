\getenv database POSTGRES_DB
\getenv app_user POSTGRES_APP_USER
\getenv app_password POSTGRES_APP_PASSWORD
\getenv proxy_password LITELLM_DB_PASSWORD
CREATE ROLE :"app_user" LOGIN PASSWORD :'app_password';
ALTER DATABASE :"database" OWNER TO :"app_user";
REVOKE CONNECT ON DATABASE :"database" FROM PUBLIC;
CREATE ROLE litellm LOGIN PASSWORD :'proxy_password';
CREATE DATABASE litellm OWNER litellm;
REVOKE CONNECT ON DATABASE litellm FROM PUBLIC;
