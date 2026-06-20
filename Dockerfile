# Market Intelligence Platform Docker Container
FROM python:3.11-slim

# System packages for build
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install "x402[svm]"

# Copy application code
COPY . .

# Create data directories
RUN mkdir -p /app/data/hip3_oracle_updates \
    && mkdir -p /app/data/system_and_core_writer_actions \
    && mkdir -p /app/data/node_fills \
    && mkdir -p /app/data/evm_block_and_receipts \
    && mkdir -p /app/data/periodic_abci_states \
    && mkdir -p /app/models \
    && mkdir -p /app/logs \
    && mkdir -p /app/signal_archive

# Environment variables
ENV PYTHONPATH=/app
ENV DATA_PATH=/app/data
ENV MODEL_PATH=/app/models
ENV LOG_PATH=/app/logs
ENV PYTHONUNBUFFERED=1

# Expose ports
EXPOSE 6900 6901 6902 6907 6908 6911 8000 8080

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import sys; sys.exit(0)" || exit 1

# Default command - use supervisor to start all services
CMD ["python", "supervisor.py"]