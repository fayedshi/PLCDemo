import urllib
import requests                      
from fastapi import APIRouter, HTTPException, Request, Query

from datetime import timedelta

from fastapi import APIRouter, Query

from influxdb_client_3 import InfluxDBClient3
import numpy as np
import pandas as pd
import io
from date_util import to_utctime

from fastapi import APIRouter, Query
from logger.demo_logger import logger
import pyarrow.parquet as pq

# 创建数据库表

# Base.metadata.create_all(bind=engine)

# app = FastAPI(title="Python CRUD System", description="基于FastAPI和SQLAlchemy的增删改查示例")

# router = APIRouter(prefix="/gran", tags=["仓房管理模块"])
router = APIRouter()


@router.get("/api/tempreport")
def show_cords_temp(request: Request, input_time: str, house_code: str):

    def fetch_questdb_row(sql_query):
        resp = requests.get(
            f"{request.app.state.quest_db_url}/exec",
            params={"query": sql_query}
        )
        resp.raise_for_status()
        data = resp.json()
        dataset = data.get("dataset", [])
        if not dataset:
            return {}
        columns = [col["name"] for col in data.get("columns", [])]
        return dict(zip(columns, dataset[0]))

    logger.info(f'input_time: {input_time}')
    # influx_client=InfluxDBClient3(host=request.app.state.quest_db_url, token=request.app.state.influx_token, database="my_db")

    temp_cols = [f"temp{i}" for i in range(140)]
    temp_all_cols = ", ".join(temp_cols)
    
    humid_cols = [f"humid{i}" for i in range(140)]
    humid_all_cols = ", ".join(humid_cols)

    if not input_time:
        where_clause = f"WHERE station_id = '{house_code}' AND timestamp >= dateadd('d', -1, now()) ORDER BY timestamp DESC LIMIT 1"
    else:
        start_time = to_utctime(input_time)
        where_clause = f"WHERE station_id = '{house_code}' AND timestamp >= '{start_time}' ORDER BY timestamp ASC LIMIT 1"

    query_temp = f"SELECT {temp_all_cols}, timestamp FROM plc_temp_data {where_clause}"
    query_humid = f"SELECT {humid_all_cols}, timestamp FROM plc_humid_data {where_clause}"

    # 2. 执行查询并合并结果
    try:
        temp_data = fetch_questdb_row(query_temp)
        humid_data = fetch_questdb_row(query_humid)

        if not temp_data and not humid_data:
            return {}

        # 合并两个字典（humid_data 里的 timestamp 会覆盖 temp_data 的，如果都需要可提前重命名）
        merged_result = {**temp_data, **humid_data}
        
        logger.debug(f'merged_result: {merged_result}')
        return merged_result  # 如果外部需要列表格式，改为 return [merged_result]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询失败: {e}")


@router.get("/api/temp-trend")
def get_history_data(request: Request,house_code: str, start_time: str,end_time: str, layer: int, options: list[str] = Query([])):

    # influx_client=InfluxDBClient3(host=request.app.state.influx_db_url, token=request.app.state.influx_token, database="my_db")
    logger.info(f'house code: {house_code}, start_time: {start_time},options: {options}')
    # 1. 动态生成 140 个列名的列表：['temp0', 'temp1', ..., 'temp139']
    
    step = 1 if layer == -1 else 4
    start_index = 0 if layer == -1 else layer
    
    full_len= 140
    partial_len= int(140/step)
    temps_arr = [f"temp{i}" for i in range(start_index, full_len, step)]
    
    str_temp_sum = " + ".join(temps_arr)
    str_temps_arr=",".join(temps_arr)

    min_temp_clause= f"cast(ROUND(MIN(LEAST({str_temps_arr}))/10.0,1) as decimal(10,1)) AS min_temp"
    max_temp_clause =f"cast(ROUND(MAX(GREATEST({str_temps_arr}))/10.0,1) as decimal(10,1)) AS max_temp"
    avg_temp_clause= f"cast(ROUND(AVG(({str_temp_sum}) / {partial_len})/10.0, 1) as decimal(10,1)) AS avg_temp"
            
    clauses=[]
    temp_clauses=[]
    humid_clauses=[]
    
    humid_cols = [f"humid{i}" for i in range(start_index, full_len, step)]
    str_humid_sum = " + ".join(humid_cols)
    str_humid_cols=",".join(humid_cols)
    min_humid_clause= f"cast(ROUND(MIN(LEAST({str_humid_cols}))/10.0,1) as decimal(10,1)) AS min_humid"
    max_humid_clause =f"cast(ROUND(MAX(GREATEST({str_humid_cols}))/10.0,1) as decimal(10,1)) AS max_humid"
    avg_humid_clause= f"cast(ROUND(AVG(({str_humid_sum}) / {partial_len})/10.0, 1) as decimal(10,1)) AS avg_humid"

    if 'min' in options:
        clauses.append(min_temp_clause)
        clauses.append(min_humid_clause)
        # temp_clauses.append(min_temp_clause)
        # humid_clauses.append(min_humid_clause)

    if 'avg' in options:
        clauses.append(avg_temp_clause)
        clauses.append(avg_humid_clause)
        # temp_clauses.append(avg_temp_clause)
        # humid_clauses.append(avg_humid_clause)

    if 'max' in options:
        clauses.append(max_temp_clause)
        clauses.append(max_humid_clause)
        # temp_clauses.append(max_temp_clause)
        # humid_clauses.append(max_humid_clause)

    clauses_str= ", ".join(clauses)
    # temp_clause_str= ", ".join(temp_clauses)
    # humid_clause_str= ", ".join(humid_clauses)
    start = to_utctime(start_time)
    end = to_utctime(end_time)

    query = f"""
        SELECT 
            {clauses_str},
            
            timestamp_floor('1h', a.timestamp) AS chart_time,
        FROM plc_temp_data a left join plc_humid_data b 
            on timestamp_floor('1h', a.timestamp)  = timestamp_floor('1h', b.timestamp)
        where 
            a.station_id= '{house_code}' and b.station_id= '{house_code}' and
            a.timestamp  between '{start}' AND '{end}' 
            AND b.timestamp  BETWEEN '{start}' AND '{end}' 
        group by chart_time 
        order by chart_time ASC
        """
    # logger.info(f'temp_clause_str: {temp_clause_str}')
    # query = f"""
    #     WITH temp_aligned AS (
    #         SELECT 
    #             {temp_clause_str},
    #             DATE_BIN(INTERVAL '1 hour', time, TIMESTAMP '1970-01-01 00:00:00') AS chart_time
    #         FROM plc_temp_data
    #         WHERE timestamp BETWEEN '{start}' AND '{end}' AND temp0 IS NOT NULL
    #         GROUP BY chart_time
    #     ),
    #     humid_aligned AS (
    #         SELECT 
    #             {humid_clause_str},
    #             DATE_BIN(INTERVAL '1 hour', time, TIMESTAMP '1970-01-01 00:00:00') AS chart_time
    #         FROM plc_humid_data
    #         WHERE timestamp BETWEEN '{start}' AND '{end}' 
    #         GROUP BY chart_time
    #     )
        
    #     SELECT 
            
    #         a.avg_temp, b.avg_humid,
    #         a.min_temp, b.min_humid,
    #         a.max_temp, b.max_humid,
    #         a.chart_time
    #     FROM temp_aligned a
    #     LEFT JOIN humid_aligned b ON a.chart_time = b.chart_time 
        
    #     ORDER BY a.chart_time ASC
    # """

    # 3. 执行查询并转换数据
    try:
        # language="sql" 显式指定使用 SQL引擎
        logger.info(f'to exectue {query}')
        resp = requests.get(
            f"{request.app.state.quest_db_url}/exec",  # 原来exp接口 "http://localhost:9000/exp"
            params={"query": query}
        )
        resp.raise_for_status()
        data = resp.json()

        dataset = data.get("dataset", [])
        if not dataset:
            return []
        columns = [col["name"] for col in data.get("columns", [])]
        # logger.info(f'found data: {(dataset)}')

        # 3. 一行列表推导式直接组装成前端需要的字典列表（原生 null 自动转为 None）
        json_structure = [dict(zip(columns, row)) for row in dataset]
        logger.info(f'json_structure: {json_structure}')
        return json_structure
    except Exception as e:
        logger.error(f"查询失败: {e}")
