import os
import time
import requests
import logging
import boto3
from selenium import webdriver
from datetime import datetime, timedelta
import tempfile
import gc
import shutil  # para copiar o ids_imagens.txt

# =========================
# Configurações via ambiente
# =========================

# Login e URLs do sistema externo
USERNAME = os.getenv("MI_USERNAME")
PASSWORD = os.getenv("MI_PASSWORD")
URL_LOGIN = os.getenv(
    "MI_URL_LOGIN",
    "https://mielectric.arnleanexar.com/Identity/Account/Login?ReturnUrl=%2F"
)
URL_IMAGEM = os.getenv(
    "MI_URL_IMAGEM_BASE",
    "https://mielectric.arnleanexar.com/SiteRegister/ViewFile?name="
)

# Configurações do S3
S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME", "rsc-ex")
AWS_REGION = os.getenv("AWS_REGION", "us-east-2")
# As credenciais da AWS virão de:
# - AWS_ACCESS_KEY_ID
# - AWS_SECRET_ACCESS_KEY
# configuradas no Render (ou IAM role se estiver em outro ambiente)

# Caminhos-raiz para arquivos importantes
raiz_fonte = "/var/data/files"
raiz_logs = "/var/data/log"

# Nome do arquivo de IDs
IDS_FILENAME = "ids_imagens.txt"

# Arquivo com a lista de IDs (cópia persistente)
IDS_INPUT_PATH = os.path.join(raiz_fonte, IDS_FILENAME)

# Arquivo de IDs dentro da imagem (repo + Docker COPY . /app)
IMAGE_IDS_PATH = os.path.join("/app/files", IDS_FILENAME)

# Arquivo com IDs já baixados
baixados_path = os.path.join(raiz_fonte, "baixados.txt")

# Arquivo com IDs que deram erro
erros_path = os.path.join(raiz_fonte, "erros_download.txt")

# Intervalo para enviar backups parciais (checkpoint)
# Ex: CHECKPOINT_INTERVAL=5000 no Render
CHECKPOINT_INTERVAL = int(os.getenv("CHECKPOINT_INTERVAL", "5000"))

# =========================
# Validações de ambiente
# =========================

missing_env = []
if not USERNAME:
    missing_env.append("MI_USERNAME")
if not PASSWORD:
    missing_env.append("MI_PASSWORD")

if missing_env:
    raise RuntimeError(
        f"Variáveis de ambiente obrigatórias não configuradas: {', '.join(missing_env)}"
    )

# Garantir que as pastas existem
os.makedirs(raiz_fonte, exist_ok=True)
os.makedirs(raiz_logs, exist_ok=True)

# =========================
# Funções auxiliares
# =========================

def carregar_lista(caminho):
    """Carrega um arquivo de texto (1 ID por linha) para um set."""
    if not os.path.exists(caminho):
        return set()
    with open(caminho, "r", encoding="utf-8") as f:
        return set(l.strip() for l in f if l.strip())


def append_baixado(caminho, nome):
    """Acrescenta um ID no arquivo de baixados."""
    with open(caminho, "a", encoding="utf-8") as f:
        f.write(nome + "\n")


def append_erro(caminho, nome, detalhe):
    """Grava uma linha de erro no arquivo de erros."""
    linha = f"{datetime.now().isoformat()} | {nome} | {detalhe}"
    with open(caminho, "a", encoding="utf-8") as f:
        f.write(linha + "\n")


def obter_cookies():
    """Abre o navegador em modo headless, faz login e retorna os cookies."""
    chrome_options = webdriver.ChromeOptions()
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    user_data_dir = tempfile.mkdtemp()
    chrome_options.add_argument(f"--user-data-dir={user_data_dir}")
    chrome_options.add_experimental_option("prefs", {
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "plugins.always_open_pdf_externally": True
    })
    try:
        navegador = webdriver.Chrome(options=chrome_options)
        navegador.get(URL_LOGIN)
        navegador.find_element("id", "Input_UserName").send_keys(USERNAME)
        navegador.find_element("id", "Input_Password").send_keys(PASSWORD)
        navegador.find_element("id", "login-button").click()
        cookies = navegador.get_cookies()
        navegador.quit()
        return {c["name"]: c["value"] for c in cookies}
    except Exception as e:
        # Aqui ainda não temos logging configurado, então levantamos o erro
        raise RuntimeError(f"Erro ao iniciar Selenium: {e}")


def enviar_checkpoint(s3, caminho_log, run_prefix, processados):
    """
    Envia cópias parciais do log, baixados.txt e erros_download.txt
    para o S3, com nomes organizados usando o prefixo da execução
    e a quantidade de IDs processados.
    """
    # Ex: 20251127-031500_image-download-log_ids_ckpt_000500.txt
    sufixo = f"{run_prefix}_ckpt_{processados:06d}"

    try:
        # Log parcial
        if os.path.exists(caminho_log):
            base, ext = os.path.splitext(os.path.basename(caminho_log))
            key_log = f"logs/{sufixo}{ext or '.txt'}"
            with open(caminho_log, "rb") as f:
                s3.put_object(
                    Bucket=S3_BUCKET_NAME,
                    Key=key_log,
                    Body=f,
                    ContentType="text/plain"
                )
            print(f"📤 Checkpoint de log enviado para o S3: {key_log}", flush=True)
            logging.info(f"📤 Checkpoint de log enviado para o S3: {key_log}")

        # baixados.txt parcial
        if os.path.exists(baixados_path):
            key_baixados = f"controle/{sufixo}_baixados.txt"
            s3.upload_file(
                baixados_path,
                S3_BUCKET_NAME,
                key_baixados
            )
            print(f"📤 Checkpoint de baixados enviado para o S3: {key_baixados}", flush=True)
            logging.info(f"📤 Checkpoint de baixados enviado para o S3: {key_baixados}")

        # erros_download.txt parcial
        if os.path.exists(erros_path):
            key_erros = f"controle/{sufixo}_erros.txt"
            s3.upload_file(
                erros_path,
                S3_BUCKET_NAME,
                key_erros
            )
            print(f"📤 Checkpoint de erros enviado para o S3: {key_erros}", flush=True)
            logging.info(f"📤 Checkpoint de erros enviado para o S3: {key_erros}")

    except Exception as e:
        print(f"⚠️ Falha ao enviar checkpoint (parcial) para o S3: {e}", flush=True)
        logging.error(f"⚠️ Falha ao enviar checkpoint (parcial) para o S3: {e}")


def main():
    # Sempre sobrescrever o ids_imagens.txt da pasta persistente
    # com a versão que veio da imagem (/app/files)
    if not os.path.exists(IMAGE_IDS_PATH):
        raise FileNotFoundError(
            f"Arquivo de IDs não encontrado na imagem: {IMAGE_IDS_PATH}. "
            "Verifique se a pasta 'files' está no repositório e se o Dockerfile está fazendo COPY . /app."
        )

    print(
        f"📄 Atualizando {IDS_FILENAME} em /var/data a partir de {IMAGE_IDS_PATH}...",
        flush=True
    )
    shutil.copy2(IMAGE_IDS_PATH, IDS_INPUT_PATH)

    # Segurança extra: se ainda assim não existir, algo deu muito errado
    if not os.path.exists(IDS_INPUT_PATH):
        raise FileNotFoundError(
            f"Arquivo de IDs não encontrado em {IDS_INPUT_PATH} mesmo após tentativa de cópia."
        )

    # Criar arquivo de log
    arquivo_log = datetime.now().strftime("%Y%m%d-%H%M%S") + "_image-download-log_ids.txt"
    caminho_log = os.path.join(raiz_logs, arquivo_log)

    logging.basicConfig(
        filename=caminho_log,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    # Prefixo da execução para organizar checkpoints
    run_prefix, _ = os.path.splitext(os.path.basename(caminho_log))
    print(f"🧾 Prefixo desta execução: {run_prefix}", flush=True)

    # Carregar IDs alvo e IDs já baixados
    ids_alvo = carregar_lista(IDS_INPUT_PATH)
    baixados_set = carregar_lista(baixados_path)

    ids_para_baixar = [i for i in ids_alvo if i not in baixados_set]

    print(f"Total de IDs no arquivo: {len(ids_alvo)}", flush=True)
    print(f"Total de IDs já baixados: {len(baixados_set)}", flush=True)
    print(f"Total de IDs novos para baixar: {len(ids_para_baixar)}", flush=True)
    print(f"Checkpoint a cada: {CHECKPOINT_INTERVAL} IDs", flush=True)

    logging.info(f"Total de IDs no arquivo: {len(ids_alvo)}")
    logging.info(f"Total de IDs já baixados: {len(baixados_set)}")
    logging.info(f"Total de IDs novos para baixar: {len(ids_para_baixar)}")
    logging.info(f"Checkpoint a cada: {CHECKPOINT_INTERVAL} IDs")

    if not ids_para_baixar:
        print("Nada novo para baixar. Encerrando.", flush=True)
        logging.info("Nada novo para baixar. Execução finalizada.")
        return

    # Login inicial
    cookies = obter_cookies()
    tempo_cookie = datetime.now()

    # Cliente S3
    s3 = boto3.client("s3", region_name=AWS_REGION)

    print("🟢 Iniciando processo de download de imagens.", flush=True)
    logging.info("🟢 Iniciando processo de download de imagens.")

    # Contadores
    total_tentativas = len(ids_para_baixar)
    total_sucesso = 0
    total_erro = 0
    processados = 0  # sucesso + erro (usado para checkpoints)

    for nome_arquivo in ids_para_baixar:

        # Renova cookies a cada 18 minutos
        if datetime.now() - tempo_cookie > timedelta(minutes=18):
            logging.info("Sessão expirada. Renovando cookies...")
            cookies = obter_cookies()
            tempo_cookie = datetime.now()

        url_final = URL_IMAGEM + nome_arquivo

        try:
            resposta = requests.get(url_final, cookies=cookies, stream=True, timeout=60)
            if resposta.status_code == 200:
                # Upload para S3
                s3.put_object(
                    Bucket=S3_BUCKET_NAME,
                    Key=nome_arquivo,
                    Body=resposta.content,
                    ContentType=resposta.headers.get("Content-Type")
                )

                total_sucesso += 1
                processados += 1
                restantes = total_tentativas - processados

                print(f"Arquivo enviado para o S3: {nome_arquivo}", flush=True)
                print(
                    f"Progresso: {processados}/{total_tentativas} processados "
                    f"({total_sucesso} sucesso, {total_erro} erro). "
                    f"Restantes: {restantes}",
                    flush=True
                )

                logging.info(f"Arquivo enviado para o S3: {nome_arquivo}")
                logging.info(
                    f"Progresso: {processados}/{total_tentativas} processados "
                    f"({total_sucesso} sucesso, {total_erro} erro). "
                    f"Restantes: {restantes}"
                )

                append_baixado(baixados_path, nome_arquivo)
                baixados_set.add(nome_arquivo)

                time.sleep(0.1)  # pausa curta para não sobrecarregar o servidor
            else:
                erro = f"Erro HTTP {resposta.status_code}"
                logging.error(f"❌ {nome_arquivo} — {erro}")
                print(
                    f"⚠️ Erro ao baixar a imagem {nome_arquivo}. "
                    f"Status: {resposta.status_code}.",
                    flush=True
                )
                append_erro(erros_path, nome_arquivo, erro)
                total_erro += 1
                processados += 1

        except Exception as e:
            erro = f"Exception: {str(e)}"
            logging.error(f"❌ {nome_arquivo} — {erro}")
            print(f"❌ Erro ao processar {nome_arquivo}: {erro}", flush=True)
            append_erro(erros_path, nome_arquivo, erro)
            total_erro += 1
            processados += 1

        finally:
            if "resposta" in locals():
                resposta.close()
                del resposta
                gc.collect()

        # Enviar checkpoint periódico
        if (
            CHECKPOINT_INTERVAL > 0
            and processados > 0
            and processados % CHECKPOINT_INTERVAL == 0
        ):
            print(f"💾 Enviando checkpoint após {processados} IDs processados...", flush=True)
            logging.info(f"💾 Enviando checkpoint após {processados} IDs processados...")
            enviar_checkpoint(s3, caminho_log, run_prefix, processados)

    # Resumo final
    print("🟡 Execução finalizada.", flush=True)
    logging.info("🟡 Execução finalizada.")

    print("===== RESUMO DA EXECUÇÃO =====", flush=True)
    print(f"Total de IDs considerados nesta execução: {total_tentativas}", flush=True)
    print(f"Total de sucessos (enviados ao S3): {total_sucesso}", flush=True)
    print(f"Total de erros: {total_erro}", flush=True)

    logging.info("===== RESUMO DA EXECUÇÃO =====")
    logging.info(f"Total de IDs considerados nesta execução: {total_tentativas}")
    logging.info(f"Total de sucessos (enviados ao S3): {total_sucesso}")
    logging.info(f"Total de erros: {total_erro}")

    # Enviar log final ao S3 (como antes)
    try:
        with open(caminho_log, "rb") as f:
            s3.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=f"logs/{os.path.basename(caminho_log)}",
                Body=f,
                ContentType="text/plain"
            )
        print(f"📤 Log final enviado para o S3: logs/{os.path.basename(caminho_log)}", flush=True)
        logging.info(f"📤 Log final enviado para o S3: logs/{os.path.basename(caminho_log)}")
    except Exception as e:
        print(f"⚠️ Falha ao enviar log final para o S3: {e}", flush=True)
        logging.error(f"⚠️ Falha ao enviar log final para o S3: {e}")

    # Enviar arquivos de controle finais (baixados.txt e erros_download.txt) para o S3
    try:
        if os.path.exists(baixados_path):
            s3.upload_file(
                baixados_path,
                S3_BUCKET_NAME,
                f"controle/{os.path.basename(baixados_path)}"
            )
            print(
                f"📤 Arquivo de controle final enviado para o S3: "
                f"controle/{os.path.basename(baixados_path)}",
                flush=True
            )
            logging.info(
                f"📤 Arquivo de controle final enviado para o S3: "
                f"controle/{os.path.basename(baixados_path)}"
            )

        if os.path.exists(erros_path):
            s3.upload_file(
                erros_path,
                S3_BUCKET_NAME,
                f"controle/{os.path.basename(erros_path)}"
            )
            print(
                f"📤 Arquivo de erros final enviado para o S3: "
                f"controle/{os.path.basename(erros_path)}",
                flush=True
            )
            logging.info(
                f"📤 Arquivo de erros final enviado para o S3: "
                f"controle/{os.path.basename(erros_path)}"
            )

    except Exception as e:
        print(f"⚠️ Falha ao enviar arquivos de controle finais para o S3: {e}", flush=True)
        logging.error(f"⚠️ Falha ao enviar arquivos de controle finais para o S3: {e}")


if __name__ == "__main__":
    main()
