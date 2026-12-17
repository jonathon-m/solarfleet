FROM python:3.12-slim

WORKDIR /opt/solfleet
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .
COPY run.sh /run.sh
RUN chmod +x /run.sh
EXPOSE 8741
CMD ["/run.sh"]
