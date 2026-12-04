FROM python:3.11-alpine

WORKDIR /app
COPY proxy.py /app/proxy.py

EXPOSE 2375

CMD ["python3", "-u", "/app/proxy.py"]
