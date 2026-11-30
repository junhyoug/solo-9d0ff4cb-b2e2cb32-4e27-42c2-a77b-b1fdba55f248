FROM python:3.12-slim

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000

# 演练为进程内内存态，单 worker 保证状态一致
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
