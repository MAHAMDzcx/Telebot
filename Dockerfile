FROM python:3.12-slim

# LibreOffice لتحويل DOC/DOCX/PPT/PPTX/ODT/RTF إلى PDF مع الحفاظ على التنسيق
RUN apt-get update \
 && apt-get install -y --no-install-recommends libreoffice-writer libreoffice-impress fontconfig \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    DATA_DIR=/data

CMD ["python", "bot.py"]
