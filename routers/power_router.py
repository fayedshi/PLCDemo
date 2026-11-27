from datetime import timedelta
from fastapi import APIRouter, Request
from influxdb_client_3 import InfluxDBClient3
import numpy as np
import pandas as pd
import requests
import io
from date_util import to_utctime
import pyarrow.parquet as pq
from fastapi import APIRouter
from logger.demo_logger import logger


router = APIRouter(tags=["能耗监测模块"])


# 显示平均功率，平均功耗
@router.get("/api/power-trend")
def get_power_history(request: Request, house_code, start_time: str,end_time: str, interval: str):
    logger.info(f"'start_time',{start_time},interval: {interval}")
    # influx_client=InfluxDBClient3(host=request.app.state.influx_db_url, token=request.app.state.influx_token, database="my_db")

    start = to_utctime(start_time)
    end = to_utctime(end_time)
    # interval='5 minutes'
# -- 1. InfluxDB v3 核心函数：将时间戳按 1 小时(INTERVAL '1 HOUR')对齐，作为前端 X 轴时间
    query = f"""
        
        SELECT 
            chart_time,
            avg_power,
            cast(ROUND(max_power4 - LAG(max_power4, 1) OVER (ORDER BY chart_time), 1) AS DECIMAL(10, 1)) AS engery_consumption
        FROM (
            SELECT 
                timestamp_floor('{interval}', timestamp) AS chart_time,
                cast(ROUND(avg(power3), 1) AS DECIMAL(10, 1)) AS avg_power,
                MAX(power4) AS max_power4
            FROM plc_power_data
            WHERE 
                station_id = '{house_code}' 
                AND timestamp BETWEEN '{start}' AND '{end}'
            GROUP BY timestamp_floor('{interval}', timestamp)
            )
        ORDER BY chart_time ASC;
        """

    # 3. 执行查询并转换数据
    try:
        # language="sql" 显式指定使用 SQL引擎
        logger.info(f'to exectue: {query}')
        resp = requests.get(
            f"{request.app.state.quest_db_url}/exp",  # 例如 "http://localhost:9000/exp"
            params={"query": query, "fmt": "parquet"}
        )
        resp.raise_for_status()
        table = pq.read_table(io.BytesIO(resp.content))


        # 4. 将 PyArrow Table 转换为 Pandas DataFrame
        if table.num_rows == 0:
            return pd.DataFrame()
        # 将 PyArrow Table 转换为 Pandas DataFrame 以便后续分析
        df = table.to_pandas()
        logger.info(f'found data\n,{df}')
        # logger.info(f"查询到 {len(df)} 条数据")
        df['timestamp'] = pd.to_datetime(df['chart_time']) + timedelta(hours=8)
        if interval=='1d':
            df['timestamp'] = df['timestamp'].dt.strftime('%Y-%m-%d')
        elif interval=='1M':
            df['timestamp'] = df['timestamp'].dt.strftime('%Y-%m')
        elif interval=='1h':
            df['timestamp'] = df['timestamp'].dt.strftime('%Y-%m-%d %H')
        # final_df = df[['timestamp', 'avg_temp', 'avg_humid']]
        # 某个时间点可能没有数据，需要将NaN转为None ,前端js可以识别null

        df = df.replace({np.nan: None})
        # logger.info('final df', final_df)

        # 6. 一键转为 Python 列表字典结构 (对应 JSON 中的 [{...}, {...}])
        # orient='records' 是关键，它会自动处理 Pandas 中的 NaN 值为 Python 的 None (即 JSON 的 null)
        json_structure = df.to_dict(orient='records')
        # logger.info('json_structure',json_structure)
        # logger.info('df.head: ',df.head())
        return json_structure
    except Exception as e:
        logger.error(f"查询失败: {e}")
    # finally:
    #     influx_client.close()

