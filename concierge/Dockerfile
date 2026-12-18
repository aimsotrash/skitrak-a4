FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY skitrak_concierge ./skitrak_concierge
COPY corpus ./corpus
COPY scripts ./scripts
COPY sql ./sql

# the API and the worker are the same image, told apart by the command. deployment/local runs one
# of each; on the fleet the worker count is what you scale
EXPOSE 8090 8091
CMD ["uvicorn", "skitrak_concierge.api:app", "--host", "0.0.0.0", "--port", "8090"]
