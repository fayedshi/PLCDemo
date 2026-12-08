import sys

import uvicorn
import asyncio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from datetime import datetime
from pymodbus.client import AsyncModbusTcpClient
from contextlib import asynccontextmanager
from config import settings
from routers import venti_router, dashboard_router
from datetime import datetime

from enums.enum_device import Device
from logger.demo_logger import logger

# ==================== 1. 全局变量 ====================
# 全局共享的 PLC 最新数据缓存（所有手机都来这里拿数据，不直接轰炸 PLC） 

DATABASE_NAME='my_db'

GLOBAL_POLLING_INTERVAL=300
GLOBAL_STORAGE_INTERVAL=300


config_data=settings.raw_config
granaries= settings.granaries
silos_cnt=len(granaries)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # logger.info(f'silo_cnt: {silos_cnt}')
    app.state.dev_addrs_objects=[]
    # plc connections
    app.state.plc_conns=[{} for _ in range(silos_cnt)]
    
    # plc Lock
    app.state.plc_locks = [asyncio.Lock() for _ in range(silos_cnt)]
    app.state.locks = [{} for _ in range(silos_cnt)]
    app.state.dev_state_locks = [asyncio.Lock() for _ in range(silos_cnt)]

    app.state.partial_read=partial_read
    app.state.write_single_reg=write_single_reg


    # temperature
    # app.state.global_plc_cache = [[] for _ in range(silos_cnt)]
    # app.state.global_display_temp_cache = [[] for _ in range(silos_cnt)]

    # # humid and power
    # app.state.global_humid_cache=[[] for _ in range(silos_cnt)]
    # app.state.global_power_cache=[[] for _ in range(silos_cnt)]

    # # GAS
    # app.state.global_gas_cache=[[] for _ in range(silos_cnt)]

    # # external_temp
    # app.state.external_temp=[None] * silos_cnt
    # # intitialize limit array with max_temp as 100 degree
    # app.state.TEMP_UPPER_LIMIT_LIST = [100] * silos_cnt

    # #  jobs
    # app.state.is_job_cancelled=[False] * silos_cnt
    # # 10/05 todo: 记录被作业占用的设备列表
    # app.state.running_devices=[{} for _ in range(silos_cnt)]

    # # alarms
    # app.state.active_alarms={}

    # # influx db
    # app.state.influx_db_url=config_data["INFLUX_DB"]['URL']
    # app.state.influx_token=config_data["INFLUX_DB"]["TOKEN"]
    
    # # customize polling frequency in different cases
    # app.state.read_temp_humid_interval={}
    # # {house_code, read_temp_humid_interval=30}, base once/1min,  5s for live 

    # app.state.read_alarm_interval=5
    # # {house_code, read_alarm_interval}, base once/2 min,  2s for live 
    # app.state.read_power_interval={}
    # app.state.read_dev_state_interval={}
    # {house_code, read_dev_state_interval}, base once/5 min,  1s for live 
    
    
    # for i in range(silos_cnt):
    #     app.state.read_temp_humid_interval[i]= 100
    #     app.state.read_power_interval[i]=300
    #     # app.state.read_alarm_interval[i]=100
    #     app.state.read_dev_state_interval[i]=300
    
    logger.info(f'read granaries: {granaries}')

    
    # async with engine.begin() as conn:
    #     # 如果表不存在，则自动创建（生产环境建议使用 Alembic 迁移）
    #     await conn.run_sync(Base.metadata.create_all)

    logger.info("connected to mysql")
    # await init_admin()
    logger.info("\n--- 📊 当前环境配置变量 ---")

    try:
        await initialize()
        yield
    finally:
        logger.info("正在断开 所有PLC 连接...")
        # for task in polling_tasks:
        #     task.cancel()

        # try:
        #     await asyncio.gather(*polling_tasks)
        # except asyncio.CancelledError:# interupted exception
        #     pass
        for plc_clients in app.state.plc_conns:
            for plc_client in list(plc_clients.values()):
                plc_client.close()
                logger.info(f"###{plc_client}采集任务已停止，与PLC的连接已释放完毕")

app = FastAPI(lifespan=lifespan)
app.include_router(dashboard_router.router, tags=["首页"])
# app.include_router(gran_router.router, tags=["仓房管理模块"])
app.include_router(venti_router.router, tags=["通风管理模块"])
# app.include_router(temp_router.router, tags=["测温模块"])
# app.include_router(power_router.router, tags=["能耗监控模块"])
# app.include_router(alarm_router.router, tags=["报警模块"])
# app.include_router(ca_config_router.router, tags=["报警模块"])
# app.include_router(gas_router.router, tags=["气体检测模块"])
# app.include_router(video_router.router, tags=["安防监控模块"])
# app.include_router(silo_access_router.router, tags=["粮仓门禁代理"])
# app.include_router(auth_router.router, tags=["登录模块"])
# app.include_router(solar_router.router, tags=["太阳能供电模块"])
# 1. 解决跨域问题（允许 Vue 前端和手机端访问）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # 生产环境建议指定具体 IP
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

async def connect_one(house_index: int, plc_index: int, ip: str, plc_port: str):
        app.state.locks[house_index][plc_index]= asyncio.Lock()
        try:
            # 替换为你的具体 PLC 库，如 AsyncModbusTcpClient(ip)
            plc_client = AsyncModbusTcpClient(ip, port = plc_port, 
                            reconnect_delay=1.0,
                            reconnect_delay_max=120 
                        )
            
            logger.info(f"【系统启动】正在尝试与 PLC house-{house_index}[{plc_index}] 建立唯一的长连接...")
            await plc_client.connect()
            logger.info(f"PLC house {house_index}[{plc_index}]物理通道已建立")
            app.state.plc_conns[house_index][plc_index] = plc_client
        except Exception as e:
            print(f"仓房 {house_index} ({ip}) 初始连接失败: {e}")
            app.state.plc_conns[house_index][plc_index] = plc_client = None


async def initialize():
    polling_tasks=[]
    tasks=[]
    for house_index, gran in enumerate(granaries):
        silo_plc_clients=[]

        cabins= gran['PLC-Cabin-List']
        for (cabinIndex, cabin) in enumerate(cabins):
            # plc_client = AsyncModbusTcpClient(cabin['PLC_IP'], port=cabin['PLC_PORT'], 
            #     reconnect_delay=1.0,
            #     reconnect_delay_max=120 
            # )

            tasks.append(connect_one(house_index, cabinIndex, cabin['PLC_IP'], cabin['PLC_PORT']))
        
        # 从配置文件中读取设备地址
        logger.info(f'current gran {gran}')
        # app.state.dev_addrs_objects.append(gran['devices_addr'])
        logger.info(app.state.dev_addrs_objects)
        
        # polling_job = asyncio.create_task(plc_polling_task(index, plc_client, gran['code']))

        # task_check_plc_connection = asyncio.create_task(check_plc_connection(index, silo_plc_clients, gran['code']))
    await asyncio.gather(*tasks, return_exceptions=True)


# 每次最多读取120个寄存器
async def partial_read(house_index, plc_index, start_address, cnt):
    plc_lock= app.state.locks[house_index][plc_index]
    async with plc_lock:
        plc_client = app.state.plc_conns[house_index][plc_index]
        result = await plc_client.read_holding_registers(address=start_address, count=cnt, device_id=1)
        if result.isError():
            raise Exception(f"【采集PLC数据失败】开始地址:{start_address} PLC 内部错误响应")
            # logger.info(f"【采集成功】温度数据: {result.registers} | 时间: ")
        return result.registers



async def write_single_reg(house_index, plc_index, start_add: int, val:int):
    # 这里容易引起问题，如果关两个窗的间隙，锁被另一个线程拿到了去开了其中一扇窗
    plc_lock= app.state.locks[house_index][plc_index]
    async with plc_lock:
        plc_client = app.state.plc_conns[house_index][plc_index]
        response = await plc_client.write_register(address=start_add, value=val, device_id=1, no_response_expected=False)
        if response.isError():
            logger.error(f"写入异常 {plc_client}, response: {response}")
            raise Exception(f'写入异常 {plc_client}, response: {response}')
        else:
            logger.info(f"{plc_client} 写入成功，当前寄存器值:, {response}")        



# async def check_plc_connection(index, plc_clients, house_code):
#     """该任务在后台独立运行，有且仅有它一个人维持与 PLC 的长连接"""
#     logger.debug('in check_plc_connection')
#     event_type='PLC_DISCONNECT'
#     while True:
#         for plc_client in plc_clients:
#             if not plc_client.connected:
#                 logger.error("【连接断开，等待自动重连】")
#                 await asyncio.sleep(3)
#                 # todo: 断开三次以上才记录alarm
#                 msg=f"❌ 通信故障：{house_code} PLC[{plc_client}] 连接断开！"
#                 await gen_alarm(event_type, '', house_code, msg)
#                 logger.info('after gen_alarm for plc')
#                 continue
#             try:
#                 await clear_alarm(event_type, '', house_code)
#             except Exception as e:
#                 logger.error(f"【PLC连接异常】: {e}")
            
#             # 每1秒采集一次
#             await asyncio.sleep(GLOBAL_POLLING_INTERVAL)

def check_cache_val(data_cache, threshold):
    for val in data_cache:
        if val >= threshold:
            logger.error(f"***************** Invalid value found: {val},时间: ")
            return False
    return True


def create_alarm_json(event_type, custom_key, house_code, msg):
    return {
        # "event": "ALARM_TRIGGER",
        "type": event_type,
        "custom_key": custom_key,
        "house_code": house_code,
        "message": msg,
        "trigger_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "clear_time": None,
        "ack": False,
        "ack_time": None,
        "cleared": False
    }

async def load_dev_states(plc_client, house_index):
    # house_index = int(house_code) -1
    states_obj= settings.granaries[house_index]['devices_addr']['states']
    states_buffer_obj={}
    # logger.info(f'dev_start: {dev_start}')
    # plc_client=websocket.app.state.plc_conns[house_index]
    # cates=['control','windows', 'dampers', 'blowers','exhaustFans','airConditioners']
    cates = [dev for dev in Device.__members__]
    
    for cate in cates:
        if cate in states_obj:
            start=states_obj[cate][0]
            end=states_obj[cate][1]
            dev_state_cache = await partial_read(plc_client, start, end - start + 1)
            states_buffer_obj[cate] = dev_state_cache

    return states_buffer_obj

# async def read_temp_data(temp_start_addr, plc_client):
#     temp_data=await partial_read( plc_client, temp_start_addr, 120)
#     # logger.info(f"【采集成功】温度数据: {global_plc_cache[0]} | 时间: ")
#     # break
#     temp_data.extend(await partial_read( plc_client,temp_start_addr+120,20))
#     return temp_data


if __name__ == "__main__":
    # 核心：啟動內置 Web 容器，監聽 0.0.0.0 允許區域網路訪問
    config = uvicorn.Config(
        app,                # 👈 核心 B：絕對不要用 "plc_server:app" 字串，直接傳 app 物件！
        host="0.0.0.0", 
        port=8000, 
        reload=False
    )
    server = uvicorn.Server(config)
    
    # 📢 核心細節 B：針對 Python 3.12+ 強行指定循環工廠
    if sys.platform == 'win32':
        # 強制利用全新的 Runner 或指定的工廠函數注入 Proactor 循環
        asyncio.run(server.serve(), loop_factory=asyncio.ProactorEventLoop)
    else:
        # 非 Windows 系統（如 Linux）直接執行
        asyncio.run(server.serve())