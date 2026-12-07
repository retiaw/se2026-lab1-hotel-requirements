# Pylint 扫描记录

Python 3.13.5，Pylint 3.3.9。在每个版本的 boan 所在目录运行同一条命令，扫描整个应用包。启用 fatal、error、warning 三类消息。源码原样提供，用空配置屏蔽其他项目或机器上的默认配置。输出文件仅删除不可移植的 absolutePath 字段，保留相对路径与源码位置。

```sh
python -m pylint --rcfile=/dev/null --disable=all --enable=E,F,W \
  --persistent=no --reports=no --output-format=json boan
```

基线返回码 0、植入版 2、修复版 0。三个 JSON 文件按版本名保存。第 147 行 E0602 是唯一告警，已按日期价的最小失败输入复核。
