FROM python:3.12-slim
RUN pip install --no-cache-dir "PyJWT>=2.9,<3" "cryptography>=42,<46"
COPY verifier.py /app/verifier.py
USER nobody
EXPOSE 9000
CMD ["python", "-u", "/app/verifier.py"]
