import sys

from sqlalchemy import select
import uvicorn
import asyncio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from datetime import datetime
from pymodbus.client import AsyncModbusTcpClient
from contextlib import asynccontextmanager
import httpx
from config import settings
from enums.enum_user_role import UserRole
from enums.enum_alarm_event import AlarmType
from models import AlarmLog
import models
from routers import alarm_router, ca_config_router, power_router, \
    temp_router,venti_router, dashboard_router, gran_router, gas_router, \
    video_router, silo_access_router,auth_router, solar_router
from routers.auth_router import get_password_hash
from schemas import AlarmLogCreate
from util import  build_influx_line_protocol, get_start_reg_addr, registers_to_val
from datetime import datetime
from database import AsyncSessionLocal, Base, engine
from routers.gran_router import read_granaries 
from enums.enum_device import Device
import asyncpg
from logger.demo_logger import logger

# ==================== 1. 全局变量 ====================
# 全局共享的 PLC 最新数据缓存（所有手机都来这里拿数据，不直接轰炸 PLC） 

DATABASE_NAME='my_db'

GLOBAL_POLLING_INTERVAL=300
GLOBAL_STORAGE_INTERVAL=300


config_data=settings.raw_config
# granaries = config_data.get('granaries', [])
granaries= settings.granaries
silos_cnt=len(granaries)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f'silo_cnt: {silos_cnt}')
    app.state.dev_addrs_objects=[]
    # plc connections
    app.state.plc_conns=[{} for _ in range(silos_cnt)]
    
    # plc Lock
    app.state.plc_locks = [asyncio.Lock() for _ in range(silos_cnt)]
    app.state.device_locks = [{} for _ in range(silos_cnt)]
    app.state.dev_state_locks = [asyncio.Lock() for _ in range(silos_cnt)]

    # temperature
    app.state.global_plc_cache = [[] for _ in range(silos_cnt)]
    app.state.global_display_temp_cache = [[] for _ in range(silos_cnt)]

    # humid and power
    app.state.global_humid_cache=[[] for _ in range(silos_cnt)]
    app.state.global_power_cache=[[] for _ in range(silos_cnt)]

    # GAS
    app.state.global_gas_cache=[[] for _ in range(silos_cnt)]

    # external_temp
    app.state.external_temp=[None] * silos_cnt
    # intitialize limit array with max_temp as 100 degree
    app.state.TEMP_UPPER_LIMIT_LIST = [100] * silos_cnt

    #  jobs
    app.state.is_job_cancelled=[False] * silos_cnt
    # 10/05 todo: 记录被作业占用的设备列表
    app.state.running_devices=[{} for _ in range(silos_cnt)]

    # alarms
    app.state.active_alarms={}
    app.state.partial_read=partial_read
    app.state.write_single_reg=write_single_reg

    # influx db
    app.state.questdb_conf = "http::addr=localhost:9000;"
    app.state.quest_db_url=config_data["QUEST_DB"]['URL']
    app.state.influx_token=config_data["QUEST_DB"]["TOKEN"]
    
    # customize polling frequency in different cases
    app.state.read_temp_humid_interval={}
    # {house_code, read_temp_humid_interval=30}, base once/1min,  5s for live 

    app.state.read_alarm_interval=5
    # {house_code, read_alarm_interval}, base once/2 min,  2s for live 
    app.state.read_power_interval={}
    app.state.read_dev_state_interval={}
    # {house_code, read_dev_state_interval}, base once/5 min,  1s for live 
    
    
    for i in range(silos_cnt):
        app.state.read_temp_humid_interval[i]= 100
        app.state.read_power_interval[i]=300
        # app.state.read_alarm_interval[i]=100
        app.state.read_dev_state_interval[i]=300
    
    logger.info(f'read granaries: {granaries}')

    
    async with engine.begin() as conn:
        # 如果表不存在，则自动创建（生产环境建议使用 Alembic 迁移）
        await conn.run_sync(Base.metadata.create_all)

    logger.info("connected to mysql")
    await init_admin()
    logger.info("\n--- 📊 当前环境配置变量 ---")
    polling_tasks=[]
    try:
        polling_tasks = await initialize()
        # polling_tasks=[]

        app.state.qdb_pool = await asyncpg.create_pool(
            host="localhost",
            port=8812,
            user="admin",
            password="quest",
            database="qdb"  # QuestDB 固定默认库名为 qdb
        )
        yield
    finally:
        await app.state.qdb_pool.close()
        logger.info("正在断开 所有PLC 连接...")
        for task in polling_tasks:
            task.cancel()

        try:
            await asyncio.gather(*polling_tasks)
        except asyncio.CancelledError:# interupted exception
            pass
        for plc_clients in app.state.plc_conns:
            for plc_client in list(plc_clients.values()):
                plc_client.close()
                logger.info(f"###{plc_client}采集任务已停止，与PLC的连接已释放完毕")

app = FastAPI(lifespan=lifespan)
app.include_router(dashboard_router.router, tags=["首页"])
app.include_router(gran_router.router, tags=["仓房管理模块"])
app.include_router(venti_router.router, tags=["通风管理模块"])
app.include_router(temp_router.router, tags=["测温模块"])
app.include_router(power_router.router, tags=["能耗监控模块"])
app.include_router(alarm_router.router, tags=["报警模块"])
app.include_router(ca_config_router.router, tags=["报警模块"])
app.include_router(gas_router.router, tags=["气体检测模块"])
app.include_router(video_router.router, tags=["安防监控模块"])
app.include_router(silo_access_router.router, tags=["粮仓门禁代理"])
app.include_router(auth_router.router, tags=["登录模块"])
app.include_router(solar_router.router, tags=["太阳能供电模块"])
# 1. 解决跨域问题（允许 Vue 前端和手机端访问）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # 生产环境建议指定具体 IP
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

async def initialize():
    for index, gran in enumerate(granaries):
        silo_plc_clients=[]
        plc_client_main = AsyncModbusTcpClient(gran['PLC_IP'], port=gran['PLC_PORT'], 
            reconnect_delay=1.0,
            reconnect_delay_max=120 
        )
        logger.info("【系统启动】正在尝试与 PLC 建立唯一的长连接...")
        await plc_client_main.connect()
        house_code = gran['code']
        silo_plc_clients.append(plc_client_main)
        app.state.plc_conns[index]['MAIN']=plc_client_main
        logger.info(f"PLC house main {house_code}【lifespan】物理通道已建立")
        if 'gas_detect' in gran:
            plc_client_gas = AsyncModbusTcpClient(gran['gas_detect']['PLC_IP'], port=gran['gas_detect']['PLC_PORT'], 
                reconnect_delay=1.0,
                reconnect_delay_max=120 
            )
            logger.info("【系统启动】正在尝试与 PLC_GAS的长连接...")
            await plc_client_gas.connect()
            logger.info(f"PLC_GAS house {house_code}物理通道已建立")
            silo_plc_clients.append(plc_client_gas)
            app.state.plc_conns[index]['GAS']=plc_client_gas

        # logger.info(f'index: {index}')
        # app.state.num_ticks[index]=1
        # 从数据库中读取该仓房的温度报警上限
        gran_list= await read_granary_max_temp(house_code)
        if gran_list:
            app.state.TEMP_UPPER_LIMIT_LIST[index] = gran_list[0].max_temp
            logger.info(f'读取house-{house_code}报警温度上限：{app.state.TEMP_UPPER_LIMIT_LIST[index]}')
        else:
            app.state.TEMP_UPPER_LIMIT_LIST[index] = gran['TEMP_UPPER_LIMIT']
            logger.info(f'未配置廒间，采用默认温度上限{gran['TEMP_UPPER_LIMIT']}C')
        
        # 从配置文件中读取设备地址
        logger.info(f'current gran {gran}')
        app.state.dev_addrs_objects.append(gran['devices_addr'])
        logger.info(app.state.dev_addrs_objects)
        
        # polling_job = asyncio.create_task(plc_polling_task(index, plc_client, house_code))

        task_check_plc_connection=asyncio.create_task(check_plc_connection(index, silo_plc_clients, house_code))

        task_read_dev_states=asyncio.create_task(check_dev_states(index, plc_client_main, house_code))

        task_read_temp=asyncio.create_task(read_temp(index, plc_client_main, house_code))
        task_check_alarm =asyncio.create_task(check_temp_alarm(AlarmType.TEMP_HIGH.name, house_code, index))
        task_store_temp=asyncio.create_task(store_temp(index, house_code))

        task_read_humid=asyncio.create_task(read_humid(index, plc_client_main, house_code))
        task_store_humid=asyncio.create_task(store_humid(index, house_code))
        
        task_read_power=asyncio.create_task(read_power(index, plc_client_main, house_code))
        task_store_power=asyncio.create_task(store_power(index, house_code))

        
        
        polling_tasks=[task_check_plc_connection, 
                task_check_alarm, 
                task_read_temp, 
                task_store_temp,
                task_read_humid, 
                task_store_humid, 
                task_read_power, 
                task_store_power,
                task_read_dev_states
                ]
        if 'gas_detect' in gran:
            # gas concentration reading
            task_read_gas=asyncio.create_task(read_gas(index, plc_client_gas, house_code))
            task_store_gas=asyncio.create_task(store_gas(index, house_code))
            polling_tasks.extend([task_read_gas, task_store_gas])
    return polling_tasks

async def init_admin():
    async with AsyncSessionLocal() as session:
        try:
            stmt=select(models.User).filter(models.User.username == "admin")
            result = await session.execute(stmt)
            logger.error(f"result: {result}")   
            # scalars().all() 获取对象列表，若为空则自动返回空数组 `[]`
            user = result.scalars().first()
            if not user:
                admin_user = models.User(
                    username="admin",
                    hashed_password=get_password_hash("admin123"),
                    role=UserRole.SUPER_ADMIN.name
                )
                session.add(admin_user)
                await session.commit()
                logger.info(f"用户admin已创建")    
        except Exception as e:
            await session.rollback()
            logger.error(f"admin用户入库失败，已自动回滚: {e}")

# 每次最多读取120个寄存器
async def partial_read(house_index, plc_client, start_address, cnt):
    # plc_lock= app.state.dev_state_locks[house_index]
    # async with plc_lock:
    result = await plc_client.read_holding_registers(address=start_address, count=cnt, device_id=1)
    if result.isError():
        raise Exception(f"【采集PLC数据失败】开始地址:{start_address} PLC 内部错误响应")
        # logger.info(f"【采集成功】温度数据: {result.registers} | 时间: ")
    return result.registers
        
async def read_granary_max_temp(gran_code):
    async with AsyncSessionLocal() as session:
        granaries = await read_granaries(
            code = gran_code, 
            name=None,
            grain_type=None, 
            keeper=None, 
            db = session
        )
        logger.info(f"【系统启动】读取到粮仓数据共 {len(granaries)} 条")
        return granaries

async def check_plc_connection(index, plc_clients, house_code):
    """该任务在后台独立运行，有且仅有它一个人维持与 PLC 的长连接"""
    logger.debug('in check_plc_connection')
    event_type='PLC_DISCONNECT'
    while True:
        for plc_client in plc_clients:
            if not plc_client.connected:
                logger.error("【连接断开，等待自动重连】")
                await asyncio.sleep(3)
                # todo: 断开三次以上才记录alarm
                msg=f"❌ 通信故障：{house_code} PLC[{plc_client}] 连接断开！"
                await gen_alarm(event_type, '', house_code, msg)
                logger.info('after gen_alarm for plc')
                continue
            try:
                await clear_alarm(event_type, '', house_code)
            except Exception as e:
                logger.error(f"【PLC连接异常】: {e}")
            
            # 每1秒采集一次
            await asyncio.sleep(GLOBAL_POLLING_INTERVAL)

def check_cache_val(measure_cache, invalid_fig_list):
    measure_set = set(measure_cache)
    for figure in invalid_fig_list:
        if figure in measure_set:
            # logger.error(f"***************** Invalid value found: {figure},时间: ")
            return False
    return True

# UNACK_ACTIVE(未确未复), ACK_ACTIVE(已确未复), UNACK_CLEAR(未确已复)
async def check_temp_alarm(event_type, house_code,index):
    logger.debug('in check_temp_alarm')
    while(True):
        if not app.state.global_plc_cache[index]:
            logger.info(f'No data in global_plc_cache[{index}], wait for 2 secs')
            await asyncio.sleep(2)
            continue
        curr_max_temp = round(max(app.state.global_plc_cache[index])/10,1)
        # logger.debig(f'current max temperature: {curr_max_temp}, limit: {app.state.TEMP_UPPER_LIMIT_LIST[index]}')
        if curr_max_temp >= app.state.TEMP_UPPER_LIMIT_LIST[index]:
            #  已经存在的话，就不去更新，保留第一条alarm
            msg = f"🔥 温度超限：house-{house_code} 当前温度 {curr_max_temp}℃ 超过设定的 {app.state.TEMP_UPPER_LIMIT_LIST[index]}℃！"
            # logger.info('to generate alarm')
            await gen_alarm(event_type,'', house_code, msg)
        # 当前温度小于阈值 0.5°的回差以上才消除警报
        elif app.state.TEMP_UPPER_LIMIT_LIST[index] - curr_max_temp >=0.5:
            # logger.info('going to clear alarm')
            await clear_alarm(event_type,'', house_code)
        await asyncio.sleep(app.state.read_alarm_interval)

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
    logger.debug(f'house-{house_index+1}, states_obj: {states_obj}')
    # plc_client=websocket.app.state.plc_conns[house_index]
    # cates=['control','windows', 'dampers', 'blowers','exhaustFans','airConditioners']
    cates = [dev for dev in Device.__members__]
    
    for cate in cates:
        if cate in states_obj:
            start=states_obj[cate][0]
            end=states_obj[cate][1]
            dev_state_cache = await partial_read(house_index, plc_client, start, end - start + 1)
            # logger.info(f'house-{house_index+1}, cate {cate}, dev_state_cache: {dev_state_cache}')
            states_buffer_obj[cate] = dev_state_cache

    return states_buffer_obj


async def save_to_history_db(alarm_data: dict):
    # 1. 使用 Pydantic 进行第一轮严格的数据校验和清洗
    try:
        validated_data = AlarmLogCreate(**alarm_data)
    except Exception as e:
        logger.info(f"❌ 报警数据格式校验失败: {e}")
        return

    # 2. 数据库会话上下文管理
    async with AsyncSessionLocal() as session:
        try:
            logger.debug(f'in AsyncSessionLocal: ,{AsyncSessionLocal}')
            # 3. 将校验通过的数据转化为 SQLAlchemy 的模型实例
            # model_dump() 会把 Pydantic 对象变回 Python 字典（老版本 Pydantic 请用 .dict()）
            db_alarm = AlarmLog(**validated_data.model_dump())
            # logger.info(f'db_alarm: {db_alarm}')
            session.add(db_alarm)
            await session.commit()
            # await session.refresh(db_alarm)
            logger.info(f"💾 报警记录已成功持久化到 MySQL，自增 ID: {db_alarm.id}")
        except Exception as e:
            await session.rollback()
            logger.info(f"❌ 报警入库失败，已自动回滚: {e}")

async def gen_alarm(event_type, custom_key, house_code, msg):
    logger.debug(f'in gen_alarm {msg}')
    alarm_key = f"{house_code}_{event_type}"
    if custom_key:
        alarm_key= f'{alarm_key}_{custom_key}'
    if alarm_key not in app.state.active_alarms or not app.state.active_alarms[alarm_key]:
        logger.info(f'======> No existing {alarm_key} in house-{house_code}, generating... ')
        alarm_data = create_alarm_json(event_type, custom_key, house_code, msg)
        app.state.active_alarms[alarm_key]= alarm_data
 
            
async def clear_alarm(event_type, custom_key, house_code):
    alarm_key = f"{house_code}_{event_type}"
    if custom_key:
        alarm_key= f'{alarm_key}_{custom_key}'
    # logger.info(f'in clear_alarm(), alarm_key: {alarm_key}')
    if alarm_key in app.state.active_alarms and app.state.active_alarms[alarm_key]:
        
        # 已经存在 {alarm_key: {}}, no more update to the empty alarm
        alarm_data = app.state.active_alarms[alarm_key]
        logger.info(f"##To clear alarm: {alarm_key}, 是否ack: {alarm_data['ack']}")
        alarm_data['cleared'] = True
        alarm_data['clear_time'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if alarm_data['ack']:
            # 将警报置空
            app.state.active_alarms[alarm_key]= {}
            # 同时已确认和已消除，才进history
            logger.info(f'准备消除alarm，并存入历史报警,{alarm_key}')
            await save_to_history_db(alarm_data)


# async def read_temp_data(temp_start_addr, plc_client):
#     temp_data=await partial_read(index, plc_client, temp_start_addr, 120)
#     # logger.info(f"【采集成功】温度数据: {global_plc_cache[0]} | 时间: ")
#     # break
#     temp_data.extend(await partial_read(index, plc_client,temp_start_addr+120,20))
#     return temp_data

# 设备故障检查
async def check_dev_states(index, plc_client, house_code):
    cates = [dev for dev in Device.__members__]  
    while(True):
        try:
            states_obj= await load_dev_states(plc_client, index)
            # logger.info(f'house-{house_code}states_obj: {states_obj}')
            for cate in cates:
                state_list = states_obj[cate]
                for dev_index, state in enumerate(state_list):
                    # mock for testing
                    # if state == 4:
                    # mock for testing
                    if state == 6:
                        msg=f"🔴 仓房 {house_code}, 设备故障：{cate}-{dev_index+1}"
                        await gen_alarm(AlarmType.DEVICE_MALFUNCTION.name, f'{cate}-{dev_index+1}', house_code, msg)
                        logger.debug(f'house-{house_code}创建alarm 设备报警 {msg}')
                    else:
                        await clear_alarm(AlarmType.DEVICE_MALFUNCTION.name, f'{cate}-{dev_index+1}', house_code)
        except Exception as e:
            logger.exception(f'############## check_dev_states in house-{house_code}发生异常: {e}, ')
        await asyncio.sleep(GLOBAL_POLLING_INTERVAL)
        # await asyncio.sleep(60)

async def read_temp(index, plc_client, house_code):
    while(True):
        try:
            temp_start = get_start_reg_addr(granaries[index], 'temp')
            temp_data=await partial_read(index, plc_client,temp_start,120)
            # logger.info(f"【采集成功】温度数据: {global_plc_cache[0]} | 时间: ")
            # break
            temp_data.extend(await partial_read(index, plc_client, temp_start+120, 20))        
            # 读取室外温度
            
            ext_temp_addr = get_start_reg_addr(granaries[index],'ext-temp')
            external_temp =await partial_read(index, plc_client,ext_temp_addr,1)
            logger.debug(f'ext_temp_addr: {ext_temp_addr} , external_temp:{external_temp}')
            # logger.info(f'temp_data: {temp_data}')
            res =  check_cache_val(temp_data, [63036])
            if not res:
                logger.info(f"house-{house_code}*****************Invalid value found in read_temp()，等待1分钟")
                # app.state.global_plc_cache[index]=[]
                await asyncio.sleep(60)
                continue
            app.state.external_temp[index]=round(external_temp[0]/10,1)
            app.state.global_plc_cache[index] = temp_data
            temp_data = [round(x / 10, 1) for x in temp_data]
            app.state.global_display_temp_cache[index] = temp_data
            # format_display_temp(index,temp_data), 
        except Exception as e:
            logger.exception(f'############## read_temp in house-{house_code}发生异常: {e}, ')
        await asyncio.sleep(GLOBAL_POLLING_INTERVAL)


async def format_display_temp(index,temp_data):
    # logger.info('after check_temp')
    app.state.global_plc_cache[index] = temp_data
    temp_data = [round(x / 10, 1) for x in temp_data]
    app.state.global_display_temp_cache[index] = temp_data

async def store_temp(index, house_code):
    while True:
        
        if not app.state.global_plc_cache[index]:
            logger.info('No data in temp cache, waiting for 2secs **********************')
            await asyncio.sleep(2)
            continue
        await prep_store_data_cache(app.state.global_plc_cache[index], house_code, 'plc_temp_data','temp')
        logger.debug(f'【温度数据存储成功 house-{house_code}】')
        await asyncio.sleep(GLOBAL_STORAGE_INTERVAL)


async def store_humid(index, house_code):
    while True:
        if not app.state.global_humid_cache[index]:
            await asyncio.sleep(2)
            continue
        await prep_store_data_cache(app.state.global_humid_cache[index], house_code, 'plc_humid_data','humid')
        # await prep_store_data_cache(humid_cache, house_code, 'plc_humid_data','humid')
        logger.debug(f'【Humidity数据存储成功 house-{house_code}】')
        await asyncio.sleep(GLOBAL_STORAGE_INTERVAL)

async def store_power(index,  house_code):
    while True:
        if(not app.state.global_power_cache[index]):
            await asyncio.sleep(2)
            continue
        await prep_store_data_cache(app.state.global_power_cache[index], house_code, 'plc_power_data','power')
        logger.debug(f'【house-{house_code}能耗数据存储成功】')
        await asyncio.sleep(GLOBAL_STORAGE_INTERVAL)


async def store_gas(index, house_code):
    while True:
        if(not app.state.global_gas_cache[index]):
            await asyncio.sleep(2)
            continue
        await prep_store_data_cache(app.state.global_gas_cache[index], house_code, 'plc_gas_data','gas')
        logger.debug(f'【house-{house_code}气体检测数据存储成功】')
        await asyncio.sleep(GLOBAL_STORAGE_INTERVAL)


async def read_humid(index, plc_client, house_code):
    while True:
        try:
            # logger.info('in process_humid')
            # 读取140个湿度数据
            humid_start = get_start_reg_addr(granaries[index],'humid')
            humid_cache=await partial_read(index, plc_client, humid_start,120)
            humid_cache.extend(await partial_read(index, plc_client,humid_start + 120, 20))
            # remove humid record with 0 value
            if not check_cache_val(humid_cache, [0, 63036]):
                logger.info(f"house-{house_code}*****************Invalid value found in read_humid()，等待1分钟")
                await asyncio.sleep(60)
                continue
            app.state.global_humid_cache[index] = humid_cache
        except Exception as e:
            logger.exception(f'house-{house_code}############## read_humid 发生异常: {e}, ')
        await asyncio.sleep(GLOBAL_POLLING_INTERVAL)

async def read_power(index, plc_client, house_code):
    while True:
        try:
            logger.debug('in read_power')
            raw_regs=await partial_read(index, plc_client,405,10)
            logger.debug(f'power raw_regs, {raw_regs}')
            data = []
            # 每次跳 2 步
            for i in range(0, len(raw_regs), 2):
                # pair = data[i:i+2]
                if i==len(raw_regs)-2:
                    # logger.debug(f'power data regs: {raw_regs[i]},{raw_regs[i+1]}')
                    consumEnerg=round(registers_to_val(raw_regs[i],raw_regs[i+1],'I')/1000,1)
                    data.append(consumEnerg)
                else:
                    data.append(round(registers_to_val(raw_regs[i],raw_regs[1+1],'f'),1))
            app.state.global_power_cache[index] = data
            logger.debug(f'能耗数据: {app.state.global_power_cache[index]}')
        except Exception as e:
            logger.error(f'house-{house_code}############## read_power 发生异常: {e}')
        await asyncio.sleep(GLOBAL_POLLING_INTERVAL)


async def read_gas(index, plc_client, house_code):
    while True:
        try:
            # logger.info('in read_gas')
            gas_start =settings.granaries[index]['gas_detect']['gas_start']
            logger.info(f'gas start: {gas_start}')
            raw_regs=await partial_read(index, plc_client,gas_start,69)
            logger.debug(f'gas raw_regs: {raw_regs}')
            for indx, reg in enumerate(raw_regs):
                if indx<32 or indx in (64,65):
                    raw_regs[indx] = round(raw_regs[indx] / 10, 1)
            if raw_regs:
                app.state.global_gas_cache[index] = raw_regs
            logger.debug(f'house-{house_code}气体检测数据: {app.state.global_gas_cache[index]}')
        except Exception as e:
            logger.error(f'house-{house_code}############## read_gas 发生异常: {e}')
        await asyncio.sleep(GLOBAL_POLLING_INTERVAL)

async def prep_store_data_cache(data_cache, house_code, table, field_prefix):
    try:
        plc_channels={}
        for i in range(0, len(data_cache)):
            plc_channels[f"{field_prefix}{i}"] = data_cache[i]
            # logger.info(global_plc_cache[i])
        device_tags = {
            "plc_type": "s7-smart200",
            "station_id": house_code
        }

        # 动态生成 len(data_cache) 个字段的行协议数据,如果这步发生异常，就直接catch，不往下走，所以build_influx_line_protocol中
        # 需要抛出异常
        influx_data_line = await build_influx_line_protocol(
            measurement = table, 
            tags = device_tags, 
            fields=plc_channels
        )
        # logger.info(f'拼接后的字符串 for 仓房-{house_code}: {influx_data_line}')
        await send_to_influx(influx_data_line)
        
    except Exception as e:
        raise Exception(f'##############prep_store_data_cache house-{house_code} 发生异常: {e}')


async def send_to_influx(payload_text: str):
    """
    底层的异步发送函数，向 InfluxDB 发送 HTTP POST 请求
    """
    headers = {
        "Authorization": f"Token {app.state.influx_token}",
        "Content-Type": "text/plain; charset=utf-8"
    }
    WRITE_URL = f"{app.state.quest_db_url}/write"

    # 使用 httpx.AsyncClient 建立异步 HTTP 客户端
    async with httpx.AsyncClient() as client:
        try:
            # content 参数接收纯文本的行协议数据（多行用 \n 分割）
            response = await client.post(WRITE_URL, headers=headers, content=payload_text, timeout=10.0)
            # InfluxDB 3 写入成功时通常返回 204 No Content
            if response.status_code == 204:
                logger.debug(f"[成功] 成功异步写入数据块，大小: {len(payload_text.splitlines())} 行，时间: ")
            else:
                raise Exception(f"[错误] 写入失败，状态码: {response.status_code}, 原因: {response.text} ")
        except Exception as e:
            raise Exception(f"[异常] 异步发送过程中发生错误，: {e} ")

async def write_single_reg(plc_client, start_add: int, val:int):
    # 这里容易引起问题，如果关两个窗的间隙，锁被另一个线程拿到了去开了其中一扇窗
    response = await plc_client.write_register(address=start_add, value=val, device_id=1, no_response_expected=False)
    if response.isError():
        logger.error(f"写入异常 {plc_client}, response: {response}")
        raise Exception(f'写入异常 {plc_client}, response: {response}')
    else:
        logger.info(f"{plc_client} 写入成功，当前寄存器值:, {response}")        

# if __name__ == "__main__":
#     # 核心：启动内置 Web 容器，监听 0.0.0.0 允许局域网（手机）访问
#     config = uvicorn.Config(
#         "plc_server:app", 
#         host="0.0.0.0", 
#         port=8000, 
#         reload=False
#     )
#     server = uvicorn.Server(config)
#     # uvicorn.run("plc_server:app", host="0.0.0.0", port=8000, reload=True)
#     # 📢 核心细节 B：针对 Python 3.12+ 强行指定循环工厂
#     # 这样既在 Windows 上使用了支持异步子进程的 ProactorLoop，又完美避开了已废弃的 set_event_loop_policy 警告
#     if sys.platform == 'win32':
#         # 强制利用全新的 Runner 或指定的工厂函数注入 Proactor 循环
#         asyncio.run(server.serve(),  loop_factory=asyncio.ProactorEventLoop)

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