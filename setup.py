from setuptools import setup, find_packages

setup(
    name="NotosDiskAnalyzer",
    version="2.1.2",
    description="A cross-platform disk space analysis tool",
    python_requires=">=3.10",
    packages=find_packages(),
    install_requires=[
        "PyQt5>=5.15.0",
        "matplotlib>=3.5.0",
        "psutil>=5.9.0",
        "pywin32>=306; sys_platform == 'win32'",
    ],
    entry_points={
        'console_scripts': [
            'diskspace-analyzer=main:main',
        ],
    },
)
