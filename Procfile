web: gunicorn --worker-class gthread --threads 100 --timeout 120 -w 1 --access-logfile - --error-logfile - --log-level info --capture-output --bind 0.0.0.0:$PORT app:app
release: flask --app app init-db
