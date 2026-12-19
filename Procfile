# Procfile for Render.com Background Worker Deployment
# This file is optional but helpful for Render to understand how to run your application

bot: python bot.py
web: uvicorn app:app --host 0.0.0.0 --port $PORT
worker: python worker.py
