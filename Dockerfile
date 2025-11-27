# Usa uma imagem base do Python
FROM python:3.11-slim

# Instala Chromium e dependências
RUN apt-get update && apt-get install -y \
    chromium-driver \
    chromium \
    fonts-liberation \
    file \
    --no-install-recommends && \
    rm -rf /var/lib/apt/lists/*


# Instala dependências Python
COPY requirements.txt .
RUN pip install --upgrade pip
RUN pip install -r requirements.txt

# Copia o código da aplicação
COPY . /app
WORKDIR /app

# Comando para rodar a aplicação
CMD ["python", "app.py"]
