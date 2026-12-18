FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py msg.py ./
COPY web web
RUN useradd --system --no-create-home app && mkdir /data && chown app /data
USER app
ENV DB_PATH=/data/lantern.db HOST=0.0.0.0 PORT=8765
VOLUME /data
EXPOSE 8765
CMD ["python", "server.py"]
