FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY looplab ./looplab
RUN pip install --no-cache-dir .
ENV LOOPLAB_STATE_DIR=/state
VOLUME ["/state"]
ENTRYPOINT ["ll"]
CMD ["serve"]
