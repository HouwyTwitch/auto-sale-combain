"""Запуск pip прямо из скачанного wheel: в дистрибутиве Python для установщика его нет."""

import runpy
import sys

sys.path.insert(0, sys.argv.pop(1))
runpy.run_module("pip", run_name="__main__")
