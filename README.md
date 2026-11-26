# 回放目录网关的条件缓存与成组失效

uri 为合成路径。headers 为参与选择的请求头，vary 为源响应所声明的头名。etag 只对目标表示有意义。dependency 版本以目录条目为单位。 合成源允许不同表示复用弱验证标记；同一标记不代表两个表示可互换。

## 输入消息

每个 JSONL 文件是一段独立输入记录。每行包括整数秒点 at、消息名称 kind 与对象 record。at 代表中间件收到消息的时刻，同一秒内按行序提交。业务时间和对应回执引用写在 record 中。

- **request**　id/uri/headers，if_none_match 是客户端的标记；allow_stale 决定能否返回标明落后的历史。
- **validate**　ticket 关联请求 id，记录是否携带 etag 与旧表示版本。
- **origin**　ticket 的源站响应，status 200 有 body、etag、vary、versions、ttl 及 shared；304 须给出所确认的 etag 和能证明的 versions。
- **edit**　edit 名及 floors，指定成组变更后各 dependency 的最低版本。
- **inspect**　查看 uri、编辑变更或请求处理。
- **restart**　网关重启。

## 示例

- late-304-after-edit.jsonl
- varied-cache-and-client-conditional.jsonl

## 读取演练资料

运行环境为 Python 3.11，只使用标准库。在根目录运行以下命令可核对文件格式及读取接口。

    python3 scenario_reader.py examples
    python3 -m unittest discover -v

资料读取器会按文件统计各类参与方消息的数量。演练记录只描述各参与方交给系统的输入。
