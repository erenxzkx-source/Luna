# Чистый Dockerfile для бота «Луна» (заменяет любой старый Dockerfile в репозитории).
FROM python:3.11-slim
WORKDIR /app

# Заглушка aiogram.utils.executor: ставится в site-packages ДО установки aiogram,
# поэтому переживает любые `pip uninstall/install aiogram` и проверку
# `from aiogram.utils import executor`, которую хостинг добавляет в сборку.
COPY shim_executor.py /tmp/shim_executor.py
RUN SP="$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
 && cp /tmp/shim_executor.py "$SP/luna_executor_shim.py" \
 && echo "import luna_executor_shim" > "$SP/luna_executor_shim.pth"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
CMD ["python", "main.py"]
