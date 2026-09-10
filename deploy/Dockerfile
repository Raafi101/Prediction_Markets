FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt /app/
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY engine /app/engine
COPY dashboard/dist /app/dashboard/dist
RUN useradd --uid 10001 --create-home trader && mkdir /app/data && chown trader:trader /app/data
USER trader
EXPOSE 8787
CMD ["python", "-m", "engine.app", "--host", "0.0.0.0"]
