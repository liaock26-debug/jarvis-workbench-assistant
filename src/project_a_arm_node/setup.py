from setuptools import find_packages, setup

package_name = "project_a_arm_node"

setup(
    name=package_name,
    version="0.1.0",
    packages=find_packages(exclude=["test"]),
    data_files=[
        ("share/ament_index/resource_index/packages", ["resource/" + package_name]),
        ("share/" + package_name, ["package.xml"]),
        ("share/" + package_name + "/config", ["config/tm5_site.example.json", "config/tm5_site.lab.json"]),
    ],
    install_requires=["setuptools"],
    package_data={package_name: ["remote_panel.html"]},
    zip_safe=False,
    maintainer="Project A Team",
    maintainer_email="root@todo.todo",
    description="Standalone cross-device Arm API v1 ROS 2 robot node and LAN bridge.",
    license="Apache-2.0",
    tests_require=["pytest"],
    entry_points={
        "console_scripts": [
            "robot_node = project_a_arm_node.robot_node:main",
            "lan_gateway = project_a_arm_node.lan_gateway:main",
            "lan_client = project_a_arm_node.lan_client:main",
            "remote_cli = project_a_arm_node.remote_cli:main",
            "local_panel = project_a_arm_node.local_panel:main",
            "team_mock = project_a_arm_node.team_mock:main",
            "fake_tm_driver = project_a_arm_node.fake_tm_driver:main",
            "arm_check = project_a_arm_node.arm_check:main",
            "arm_teach = project_a_arm_node.arm_check:teach_main",
            "arm_vision = project_a_arm_node.arm_vision:main",
        ],
    },
)
