
设置 Gunicorn + Systemd
/etc/systemd/system/edition_app.service 示例：
```
[Unit]
Description=Gunicorn instance to serve edition_app
After=network.target

[Service]
User=www-data
Group=www-data
WorkingDirectory=/var/www/edition_app
Environment="PATH=/var/www/edition_app/venv/bin"
ExecStart=/var/www/edition_app/venv/bin/gunicorn --workers 3 --bind 127.0.0.1:8000 wsgi:app

[Install]
WantedBy=multi-user.target
```

bash:
```
sudo systemctl daemon-reload
sudo systemctl start edition_app
sudo systemctl enable edition_app
```


To Server:
git push and pull.
run makefile in your server.

Secrets:
Copy `myapp/secrets.example.txt` to `myapp/secrets.txt` and fill `secret_key` / `resend_api_key`.
`secrets.txt` is gitignored; do not commit it.

## 活动板节日主题

首次部署时，将 [myapp/holiday_themes.example.json](myapp/holiday_themes.example.json) 复制为 `myapp/holiday_themes.json`。Git 会忽略这份本地配置。管理员编辑后保存，刷新活动列表即可生效。使用 Python 标准库读取，无需额外安装依赖。

- 复制对应节日的一行，保留节日名，按 `YYYY-MM-DD` 填写完整公历日期。跨年只需一行。
- 每条排期之间用英文逗号分隔，最后一条末尾不加逗号。清空排期时保留 `[]`。
- 排期按服务器当地日期计算，包含首尾两天。日期重叠时取第一条，未排期时使用日常样式。每年需手动补充新一年的排期。
- 调试模式可用 `/lightboard/?theme=sjtu-anniversary` 预览交大校庆，`?theme=labor-day` 预览五一，`?theme=mid-autumn` 预览中秋，`?theme=default` 查看日常样式。

所有主题共用 [holiday.css](myapp/app/subsystems/events/static/holiday.css)。每个节日在 [img/holidays](myapp/app/subsystems/events/static/img/holidays) 下有一个 SVG 文件。页头和空列表使用 `#scene`，顶部挂饰、标题装饰、日期图标和底纹分别使用 `#trim`、`#hat`、`#mark`、`#paper`。卡片装饰 `#edge` 垂直排列三行等高的图案，按活动顺序轮换。

交大校庆的日期图标单独使用[上海交通大学视觉形象识别系统](https://vi.sjtu.edu.cn/index.php/articles/bulletin/13)提供的校徽原图 `sjtu-emblem.png`。
