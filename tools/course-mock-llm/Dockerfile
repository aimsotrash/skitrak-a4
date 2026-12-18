FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# the course's file, unmodified. See README.md for the checksum
COPY mock_llm.py .

EXPOSE 9000
# run it the way the course's own docstring says to, Flask development server and all: these are
# the graded numbers, so the invocation should be the one the assignment describes
CMD ["python3", "mock_llm.py"]
