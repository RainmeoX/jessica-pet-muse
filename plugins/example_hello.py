"""示例插件：放进 plugins/ 的 .py 会自动加载，右键菜单「插件」里出现。
插件需提供 NAME 和 run(pet) 函数，返回值会显示在气泡里。"""
NAME = "示例插件：打招呼"

def run(pet):
    pet.play("special")
    return "主人，这是插件说的话"
