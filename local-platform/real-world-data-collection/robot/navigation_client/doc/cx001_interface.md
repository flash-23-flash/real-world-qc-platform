1.1 建图功能
1.1.1 开始建图
type: service
name: /local_nav/start_mapping
msg:
protocol/msg/service_trigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string messages

command line test:
ros2 service call /local_nav/start_mapping protocol/srv/ServiceTrigger {}
1.1.2 结束并保存地图
type: service
name: /local_nav/save_mapping
msg:
protocol/srv/SaveMap

msg struct:

string map_name
---
bool success
int8  ret_error  # 接口错误码
string message

command line test:
        ros2 service call /local_nav/save_mapping protocol/srv/SaveMap "map_name: 'test'"
1.1.3 取消建图
type: service
name: /local_nav/cancel_mapping
msg:
protocol/srv/ServiceTrigger

msg struct:

--
bool success
int8  ret_error  # 接口错误码
string message

command line test:
ros2 service call /local_nav/cancel_mapping protocol/srv/ServiceTrigger {}
1.1.4 获取地图列表  (20260115之后的版本支持）
type: service
name: /local_nav/local_get_map_list
msg:
protocol/srv/GetMapList

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message
string[] map_list

command line test:
ros2 service call /local_nav/local_get_map_list protocol/srv/GetMapList {}
1.1.5 获取导航点
type: service
name: /local_nav/get_patrol_point
msg:
protocol/srv/GetPatrolPoint

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message
string patrol_points  # 巡检点列表，JSON格式字符串数组

command line test:
ros2 service call /local_nav/get_patrol_point protocol/srv/GetPatrolPoint {}

参考的patrol_points json数据：
[
    {
        "type": 1,
        "name": "p1",
        "pose": {
            "x": 0.755326,
            "y": -0.093427,
            "z": 0,
            "yaw": -0.129259
        }
    },
    {
        "type": 1,
        "name": "p2",
        "pose": {
            "x": 1.987302,
            "y": -0.31054,
            "z": 0,
            "yaw": 0.318588
        }
    }
]
1.1.6 记录点位（20260114之后的版本支持）
一张地图的同个点位名字，不会进行覆盖，会返回失败
建图模式下也能记录点位
type: service
name: /local_nav/record_point
msg:
protocol/srv/MapPoint

msg struct:

int8 type # type=1 普通点 type=2 充电点
string point_name
---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
ros2 service call /local_nav/record_point protocol/srv/MapPoint "type: 1
point_name: 'point1'"

1.1.7 删除点位（20260114之后的版本支持）
type: service
name: /local_nav/delete_map_point
msg:
protocol/srv/MapPoint

msg struct:

int8 type # type可以不赋值
string point_name
---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
ros2 service call /local_nav/delete_map_point protocol/srv/MapPoint "type: 0
point_name: 'point1s'"
1.1.8 根据选择的地图点记录点位（不需要定位就能调用）
type: service
name: /local_nav/record_pose_by_select
msg:
protocol/srv/PoseBySelect

msg struct:

string map_name
string pose_name
geometry_msgs/PoseStamped select_pose
---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
1.1.9 获取特定地图导航点位(不需要定位)
type: service
name: /local_nav/get_patrol_point_by_map_name
msg:
protocol/srv/GetPatrolPointByMapName

msg struct:

string map_name
---
bool success
int8  ret_error  # 接口错误码
string message
string patrol_points  # 巡检点列表，JSON格式字符串数组

comman line test:
1.1.10 删除特定地图点位(不需要定位)
type: service
name: /local_nav/delete_map_point_with_map_name
msg:
protocol/srv/MapPointWithMapName

msg struct:

#一般点
int8 NORMAL_POINT = 1
#充电点
int8 CHARGE_POINT = 2

int8 type
string point_name
string map_name
---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
1.1.11 获取特定地图图片及地图信息
type: service
name: /local_nav/get_map_info
msg:
protocol/srv/GetMapInfo

msg struct:

string map_name
---
bool success
int8  ret_error  # 接口错误码
string message
nav_msgs/OccupancyGrid map_data

comman line test:
1.1.12 导出地图
将地图文件导出到特定路径
type: service
name: /local_nav/export_map_datas
msg:
protocol/srv/MapDatas

msg struct:

string map_name
string path #例如 /home/robot/logs/turing
---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
1.1.13 加载地图
将特定路径下的文件加载到导航地图的
type: service
name: /local_nav/load_map_datas
msg:
protocol/srv/MapDatas

msg struct:

string map_name
string path #例如 /home/robot/logs/turing
---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
1.1.14 获取当前使用的地图
type: service
name: /local_nav/get_current_use_map
msg:
protocol/srv/GetCurrentUseMap

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message
string cur_use_map

comman line test:


获取建图时的机器人位置、激光点数据、实时地图等


1.2 定位功能
1.2.1 开始全局定位功能 (20260115之后的2d版本支持传入地图名）
开启定位的同时，会默认启动感知、启动导航
地图名字为空时，则使用最近使用的地图名(如上一次建图保存的名字、上次定位时传入的地图名)
type: service
name: /local_nav/start_global_local
msg:
protocol/srv/StartGlobalLocal

msg struct:

string map_name
bool use_init_pose #true--use init pose for init, false-- use global relocal
geometry_msgs/Pose init_pose
---
bool success
int8  ret_error  # 接口错误码
string message

command line test:
ros2 service call /local_nav/start_global_local protocol/srv/StartGlobalLocal "map_name: 'test'
use_init_pose: false
init_pose:
  position:
    x: 0.0
    y: 0.0
    z: 0.0
  orientation:
    x: 0.0
    y: 0.0
    z: 0.0
    w: 1.0"

1.2.2 获取实时定位时的机器人位置 (10hz)
type: topic
name: /tracked_pose
msg:
geometry_msgs/msg/PoseStamped


1.2.3 定位模式切换成空闲状态
定位空闲的同时，会默认停止感知
type: service
name: /local_nav/set_global_local_idle
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string messages

command line test:
ros2 service call /local_nav/set_global_local_idle protocol/srv/ServiceTrigger {}
 1.2.4 定位状态
通过1.6.3访问即可
type: topic
name: /localization/heart_beat
msg: common_msgs/msg/SystemStatus用途：外部模块订阅该话题，读取 status_string 判断当前模式和状态。字段：
status_string: "mode:state"
常见值：
AD_IDLE:IDLE
AD_MAPPING:MAPPING
AD_LOCALIZATION:LOCALIZATION_INIT
AD_LOCALIZATION:LOCALIZING
判断定位中：
msg->status_string == "AD_LOCALIZATION:LOCALIZING"
判断定位模式（含初始化中）：
msg->status_string == "AD_LOCALIZATION:LOCALIZATION_INIT" ||
msg->status_string == "AD_LOCALIZATION:LOCALIZING"
1.3 导航功能
1.3.1 导航到点（包含普通点、充电点）
type: service
name: /local_nav/navigation_point
msg:
protocol/srv/NavigationPoint

msg struct:
# type=1(一般点) =2(充电点) 为2时target_pose保持默认值即可
# type=3(结束充电，并离开充电桩一定距离)
int8 type
geometry_msgs/Pose target_pose
---
bool success
int8  ret_error  # 接口错误码
string message

command line test:
ros2 service call /local_nav/navigation_point protocol/srv/NavigationPoint "type: 1
target_pose:
  header:
    stamp:
      sec: 0
      nanosec: 0
    frame_id: 'map'
  pose:
    position:
      x: 2.0
      y: 0.0
      z: 0.0
    orientation:
      x: 0.0
      y: 0.0
      z: 0.0
      w: 1.0"

1.3.1.1 高精导航到点（包含普通点、充电点）
到达精度2cm 1度
type: service
name: /local_nav/navigation_point_precise
msg:
protocol/srv/NavigationPoint

msg struct:
# type=1(一般点)
int8 type
geometry_msgs/Pose target_pose
---
bool success
int8  ret_error  # 接口错误码
string message

command line test:
ros2 service call /local_nav/navigation_point_precise protocol/srv/NavigationPoint "type: 1
target_pose:
  header:
    stamp:
      sec: 0
      nanosec: 0
    frame_id: 'map'
  pose:
    position:
      x: 2.0
      y: 0.0
      z: 0.0
    orientation:
      x: 0.0
      y: 0.0
      z: 0.0
      w: 1.0"

1.3.2 推理轨迹跟踪是否使用odom坐标系
data=true 使用odom坐标系；false不适用odom坐标系
type: service
name: /local_nav/trajchunk_by_odom
msg:
protocol/srv/ServiceSetBool

msg struct:
bool data # true: enable; false: disable
---
bool res
int8  ret_error  # 接口错误码
string message  # 成功或者失败的描述

comman line test:
ros2 service call /local_nav/trajchunk_by_odom protocol/srv/ServiceSetBool "data: true"

1.3.3 推理轨迹跟踪
默认是基于map坐标系，通过1.3.2接口可以切换成基于odom坐标系
type: topic
name: /trajectory_chunk
msg:
std_msgs/msg/String

msg struct:
string data

command line test:
rostopic pub /trajectory_chunk std_msgs/String '{"data": "{\"timestamp\": {\"sec\": 1234567890, \"nanosec\": 123456789}, \"chunk_id\": 2, \"poses\": [[0.0, 0.0, 0.0], [0.2, 0.0, 0.0]]}"}'

1.3.4 数据回放轨迹跟踪
默认是基于map坐标系，通过1.3.2接口可以切换成基于odom坐标系 chunk_id为0时代表记录机器当前位置为原点 后续所有poses都会转换到该坐标下进行跟踪
type: topic
name: /trajectory_chunk/odom_from_start_position
msg:
std_msgs/msg/String

msg struct:
string data

command line test:
rostopic pub /trajectory_chunk/odom_from_start_position std_msgs/String '{"data": "{\"timestamp\": {\"sec\": 1234567890, \"nanosec\": 123456789}, \"chunk_id\": 0, \"poses\": [[0.0, 0.0, 0.0], [0.2, 0.0, 0.0]]}"}'

导航到语义目标点（暂无）
type: service
name: /local_nav/navigation_vlm_point
msg:
protocol/srv/NavigationVlmPoint

msg struct:

geometry_msgs/PoseStamped start_pose     # 机器人位置
geometry_msgs/PoseStamped goal_pose      # 操作对象位置
bool found_goal                          # 是否找到操作物体
bool explore                             # 是否需要探索环境
---
bool success
int8  ret_error  # 接口错误码
string message


暂停任务(暂无实现)
type: service
name: /local_nav/pause_navigation_task
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message
恢复任务（暂无实现）
type: service
name: /local_nav/resume_navigation_task
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message
1.3.4 取消/停止任务
type: service
name: /local_nav/stop_navigation_task
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
ros2 service call /local_nav/stop_navigation_task protocol/srv/ServiceTrigger {}


1.3.5 导航规控模块重置
type: service
name: /local_nav/reset_navigation
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message

command line test:
ros2 service call /local_nav/reset_navigation protocol/srv/ServiceTrigger {}

comman line test:
ros2 service call /local_nav/reset_navigation protocol/srv/ServiceTrigger {}


1.4 感知功能
1.4.1 感知功能的启动
type: service
name: /local_nav/start_perception
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string message

comman line test:
ros2 service call /local_nav/start_perception protocol/srv/ServiceTrigger {}

1.4.2 感知功能停止
type: service
name: /local_nav/stop_perception
msg:
protocol/msg/ServiceTrigger

msg struct:

--
bool success
int8  ret_error  # 接口错误码
string messages

comman line test:
ros2 service call /local_nav/stop_perception protocol/srv/ServiceTrigger {}

1.4.3 虚拟墙数据的获取
虚拟墙json数据的参考，在字段datas中虚拟墙的json协议
type: service
name: /local_nav/get_virtual_marks
msg:
protocol/srv/VirtualMarksInfo

msg struct:

# 获取时传入地图名,设置时传入json
# 为空时则使用最近使用过的地图，如建图保存的，初始化下发的地图名
string param
---
bool success
int8  ret_error  # 接口错误码
string message
string datas # 虚拟墙json数据

1.4.4 虚拟墙数据的更新
全量下发全量更新
type: service
name: /local_nav/set_virtual_marks
msg:
protocol/msg/VirtualMarksInfo

msg struct:
#获取时传入地图名,设置时传入json
string param
---
bool success
int8  ret_error  # 接口错误码
string message
string datas
1.4.5 对准外卖柜中心点信息的获取
返回
外部：
type: service
name: /local_nav/align_cabinet
msg:
protocol/srv/AlignCabinet
msg struct:
# type=0 取餐柜 type=1 送餐机器人
int8 type

---
bool success
int8  ret_error  # 接口错误码
string message

command line test:
ros2 service call /local_nav/align_cabinet protocol/srv/AlignCabinet "{type: 0}"




内部：
command line test:
ros2 launch perception_target_line target_line_launch.py

# cmd包含四种模式
# cmd=0：取餐柜 + 无容器
# cmd=1：送餐柜 + 无容器
# cmd=2：取餐柜 + 有容器
# cmd=3：送餐柜 + 有容器
ros2 service call /perception_target_line/cmd perception_msgs/srv/CostmapCommand "{cmd: 0, param: \"\"}"
1.4.6 BEV功能的打开及关闭
type: service
name: /local_nav/bev_ctrl
msg:
protocol/srv/ServiceSetBool

msg struct:
bool data # true: enable; false: disable
---
bool res
int8  ret_error  # 接口错误码
string message  # 成功或者失败的描述
1.4.7 夹爪距离功能的打开及关闭
type: service
name: /local_nav/gripper_obs_dis_ctrl
msg:
protocol/srv/ServiceSetBool

msg struct:
bool data # true: enable; false: disable
---
bool res
int8  ret_error  # 接口错误码
string message  # 成功或者失败的描述

1.5 安全遥控功能
1.5.1 启停安全遥操（底层需要切换障碍物地图）
启动后会停止导航规控模块
type: service
name: /local_nav/safety_ctrl_locally
msg:
protocol/srv/ServiceSetBool

msg struct:
bool data # true: enable; false: disable
---
bool res
int8  ret_error  # 接口错误码
string message  # 成功或者失败的描述

comman line test:
ros2 service call /local_nav/safety_ctrl_locally protocol/srv/ServiceSetBool "data: true"

1.5.2 安全遥操的速度控制（需要启动安全遥操功能）
type: topic
name: /local_nav/safety_ctrl_cmd_vel
msg:
geometry_msgs/msg/Twist

1.5.3 安全遥操反馈 （下发一次安全遥操的速度控制,反馈一次）
type: topic
name: /local_nav/safety_nav_state
msg:
protocol/msg/SafetyNavState

--字段说明
# 安全控制模式是否开启
bool safety_mode_enable
# 是否已触发安全控制策略
bool safety_strategy_triggered
# 感知认为的距离底盘运动方向最近障碍物的距离(单位为米)
# 非连续（0.1-0.3都表示为0.3 最大值0.55 地图属性决定）
float32 obs_distance

1.5.4 EX001肘部急停信息
type: topic
name: /local_nav/elbow_safety_info
msg:
protocol/msg/ElbowSafetyInfo

hz: 5hz


--字段说明
# 是否已触发安全控制策略
bool safety_strategy_triggered
# 肘部传感器的最小距离
float32 obs_min_distance

1.6 其他功能
1.6.1 获取当前状态码（5hz）
（如导航中、建图中、重定位中等，属于程序正常运行过程中的任务状态） -- 定频（可做心跳）
type: topic
name: /local_nav/system_status
msg:
protocol/msg/LocalNavStatus

msg struct:

#详细状态码定义见 protocol/msg/EnumLocalNavStatus
std_msgs/Header header
int32 status_code
string status_string

comman line test:
ros2 topic echo /local_nav/system_status

状态码定义（部分中间态状态码还没有）
enum SystemStatusMap {

    idle = 31000, //空闲

    in_mapping = 31001, //建图中
    mapping_loop_closure = 31002, //回环中
    mapping_in_save_map = 31005, //保存地图中
    mapping_save_map_success = 31003, //保存地图成功
    mapping_save_map_failed = 31004, //保存地图失败


    lose_localization = 32001, //定位丢失
    initlize_point_in_map = 32002, //下发位置初始化中
    relocal_in_total_map = 32003, //全局重定位中
    relocal_in_total_map_success = 32004, //下发位置初始化成功
    relocal_in_total_map_failed = 32005, //下发位置初始化失败

    nav_planning = 33001, //规划中
    nav_avoid_obs = 33002, //避障中
    nav_following_path = 33003, //跟线中
    nav_reach_goal = 33006, //到达目标点
    nav_unreach_goal = 33004, //目标点不可达
    nav_running = 33005, //导航执行任务中

    wait_for_nav_cancel_goal_finish = 33007, //等待取消任务完成
    nav_cancel_goal_finish = 33008, //取消任务完成

};
后面从protocol/msg/local_nav_interface/EnumLocalNavStatus.msg获取
[图片]


1.6.2 系统错误码
（定位导航系统的一些错误，如传感器异常、程序异常挂死、程序运行异常报错等，属于阻碍程序运行的错误） --有错误时5hz发出，无错误则不发出
改为2Hz发出
模块错误码的设计
type: topic
name: /local_nav/system_error
msg:
protocol/msg/ErrorCode

msg struct:

std_msgs/Header header
int32[] error_code
string[] error_string

comman line test:
ros2 topic echo /local_nav/system_error
1.6.3 定位导航算法模块在线状态(5Hz)
type: topic
name: /local_nav/algorith_module_state
msg:
protocol/msg/ModuleState

msg struct:

#详细状态码定义见 protocol/msg/EnumModuleState
std_msgs/Header header
uint8  localization_module_state  # 0-不在线 1-在线且空闲 2-在线且处于建图模式 3-在线且处于定位模式 4-全局重定位中
uint8  navigation_module_state    # 0-不在线 1-在线
uint8  perception_module_state    # 0-不在线 1:初始化 2:空闲 3:活跃 4:暂停

comman line test:
ros2 topic echo /local_nav/algorith_module_state
1.6.4 全模块停止(对外SDK调用，主要场景是想停用定位导航算法，用自己算法)
停止后，则不再响应服务请求，除非调用启动(20251219修改)
停止后，其他单模块接口启动仍然能调用
type: service
name: /local_nav/stop_all_module
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string messages

command line test:
ros2 service call /local_nav/stop_all_module protocol/msg/ServiceTrigger {}
1.6.5 全模块启动
type: service
name: /local_nav/start_all_module
msg:
protocol/msg/ServiceTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string messages

command line test:
ros2 service call /local_nav/start_all_module protocol/msg/ServiceTrigger {}

1.6.6 获取功能参数
后续json在功能参数json协议中更新
type: service
name: /local_nav/get_algorith_params
msg:
protocol/msg/JsonDataTrigger

msg struct:

---
bool success
int8  ret_error  # 接口错误码
string messages
string params_data # json

params_data示例：
{
    "safety_ctrl_min_avoid_dis": 0.1
}

command line test:

1.6.7 设置功能参数
type: service
name: /local_nav/update_algorith_params
msg:
protocol/msg/SetJsonData

msg struct:

string data
---
bool success
int8  ret_error  # 接口错误码
string messages

command line test:
1.6.8 恢复出厂设置
删除用户使用期间产生相关的数据
现阶段是删除/opt/xr/turing/map_data/下的所有内容
type: service
name: /local_nav/restore_factory_setting
msg:
protocol/srv/common/FactoryReset.srv

msg struct:

# 恢复出厂设置（多模块通用）
# 重置类型
uint8 USER_RESET = 0    # 用户重置
uint8 reset_type
---
string message
bool success
#如各模块有特殊情况会重置失败，自行添加错误码
uint32 ERROR_CODE_NONE = 0
uint32 error_code

2.0 软件系统模式切换的接口交互图
感知-应用交互v1.0
暂时无法在飞书文档外展示此内容
感知-应用交互v1.1
暂时无法在飞书文档外展示此内容
暂时无法在飞书文档外展示此内容

感知-应用交互v2.0
odom坐标系障碍物地图跟map坐标系障碍物地图分开--待开发
暂时无法在飞书文档外展示此内容
