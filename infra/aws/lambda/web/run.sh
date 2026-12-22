#!/bin/sh
cd "${LAMBDA_TASK_ROOT:?}" || exit 1
exec ./app
