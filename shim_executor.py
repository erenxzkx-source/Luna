"""
Заглушка для проверки сборки на bothost.ru.
Хостинг после установки aiogram 3 выполняет `from aiogram.utils import executor`,
а этого модуля в aiogram 3 нет (он был только в aiogram 2). Заглушка делает так,
чтобы такая проверка проходила. Сам бот модуль executor НЕ использует.
Если установлен настоящий aiogram 2, используется настоящий executor.
"""
import sys
import types
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec

_NAME = "aiogram.utils.executor"


class _Loader(Loader):
    def create_module(self, spec):
        mod = types.ModuleType(spec.name)

        def _stub(*args, **kwargs):
            raise RuntimeError("aiogram.utils.executor отсутствует в aiogram 3 (это заглушка).")

        mod.start_polling = _stub
        mod.start_webhook = _stub
        return mod

    def exec_module(self, module):
        pass


class _Finder(MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == _NAME:
            return ModuleSpec(fullname, _Loader())
        return None


# в конец списка: настоящий модуль (если он есть) имеет приоритет
if not any(isinstance(f, _Finder) for f in sys.meta_path):
    sys.meta_path.append(_Finder())
