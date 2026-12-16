FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY assets assets
COPY data data
CMD ["python", "-m", "app.bot"]
