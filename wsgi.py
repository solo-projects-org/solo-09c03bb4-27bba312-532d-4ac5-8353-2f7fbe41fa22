# -*- coding: utf-8 -*-
"""本地开发入口：python -m wsgi 或 python wsgi.py。

容器内生产运行使用 gunicorn，见 Dockerfile / docker-compose.yml。
"""
from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
