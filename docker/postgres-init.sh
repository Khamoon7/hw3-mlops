#!/bin/sh
# Две раздельные базы: приложение агента и учебный сервис предметной области
set -e
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<SQL
CREATE DATABASE nimbus_app;
CREATE DATABASE nimbus_domain;
SQL
