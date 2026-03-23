FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py chat_proxy.py search_proxy.py page_reader.py settings.py ./
COPY web ./web

EXPOSE 8000

CMD sh -c 'uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}'
