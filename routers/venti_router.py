import asyncio
from fastapi import APIRouter, Request, HTTPException
from fastapi import Request, WebSocket
import asyncio
from config import settings
from logger.demo_logger import logger

router = APIRouter()


@router.websocket("/ws/dev-state/{house_index}/{cc_index}")
async def websocket_dev_state_endpoint(websocket: WebSocket, house_index: int, cc_index: int):
    await websocket.accept()
    logger.info(f"发现/ws/dev-state/{house_index}/{cc_index}前端客户端已连接！")
    try:
        # house_index = int(house_index)
        states_obj= settings.granaries[house_index]['PLC-Cabin-List'][cc_index]['states']
        states_buffer={}
        # logger.info(f'dev_start: {dev_start}')
        # plc_client = websocket.app.state.plc_conns[house_index][cc_index]
        # logger.info(f'plc_client: {plc_client}')
        cates=['switch','simple_window','fan_window','valve', 'fan']
        while True:
            for cate in cates:
                if cate in states_obj:
                    start=states_obj[cate][0]
                    end=states_obj[cate][1]
                    dev_state_cache = await websocket.app.state.partial_read(house_index, cc_index, start, end - start + 1)
                    states_buffer[cate] = dev_state_cache
            
            # unify simple_window', 'fan_window' as one window category
            win_states= states_buffer['simple_window'] + states_buffer['fan_window']
            states_buffer.pop("simple_window", None)
            states_buffer.pop("fan_window", None)
            states_buffer['window'] = win_states    
            logger.debug(f'states_buffer: {states_buffer}')
            await websocket.send_json(states_buffer)
            # send to vue every 2 sec
            await asyncio.sleep(1)
    except Exception as e:
        logger.info(f"ws/dev-state/house_{house_index}/{cc_index}客户端断开连接 : {e}")


@router.get("/api/dev-address")
async def get_dev_addr_list(house_index):
    # house_index = int(house_index) -1
    # return settings.granaries[house_index]['devices_addr']
    addr_obj= settings.granaries[int(house_index)]

    # windows_obj={'windows',addr_obj['windows']}
    # if addr_obj['fan-window']
    # key_list=['windows','fanWindow','blowerWindow','ac']
    # windows_obj= {key:addr_obj[key] for key in key_list if key in addr_obj}
    return addr_obj

#  设备控制接口
@router.post("/api/dev/control")
async def control_window(request: Request, data: dict,  ):
    action = data.get('action')
    dev_id=data.get('dev_id')
    house_index = data.get('house_index')
    cc_index= data.get('cc_index')
    print(f'准备写入设备id {dev_id} , action: {action}')
    
    try:
        # plc_client = request.app.state.plc_conns[house_index][cc_index]
        # logger.info('got plc client')
        await request.app.state.write_single_reg(house_index, cc_index, dev_id, action)
        print(f'写入PLC成功, 设备id {dev_id}，动作 {action}')
    except Exception as e:
        logger.error(f"/api/dev/control 写入PLC异常: {e}")
        raise HTTPException(status_code=500, detail=f"仓房{data.get('house_index')} 写入PLC失败，设备id {dev_id}，动作 {action}")
    return {"status":"success", "message": f"仓房{data.get('house_index')} 写入PLC成功，设备id {dev_id}，动作 {action}"}


async def read_dev_state(request, plc_client, house_index, category, dev_id_suffix):
    states_obj= settings.granaries[house_index]['devices_addr']['states']
    start=states_obj[category][0]
    dev_state = await request.app.state.partial_read(house_index, plc_client, start + dev_id_suffix -1, 1)
    return dev_state
