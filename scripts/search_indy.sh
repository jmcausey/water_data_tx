#!/bin/sh

for lake in $1; do
    echo "=== $lake ==="
    curl -sS -o /dev/null -w '%{http_code}\n' \
      "https://www.waterdatafortexas.org/reservoirs/individual/${lake}-30day.csv"
done
