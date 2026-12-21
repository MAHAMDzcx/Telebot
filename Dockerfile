FROM python:3.12-slim

# LibreOffice لتحويل DOC/DOCX/PPT/PPTX/ODT/RTF إلى PDF مع الحفاظ على التنسيق.
# الخطوط مهمة: بدون Liberation (المطابقة لـ Times/Arial) وخطوط عربية يستبدل
# LibreOffice الخطوط بـ DejaVu الأعرض فتنكسر العناوين ويتداخل النص.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libreoffice-writer libreoffice-impress fontconfig \
      fonts-liberation fonts-dejavu-core fonts-noto-core fonts-hosny-amiri \
 && fc-cache -f \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    DATA_DIR=/data

CMD ["python", "bot.py"]
