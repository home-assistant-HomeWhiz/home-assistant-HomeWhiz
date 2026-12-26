# Develop on Linux

You need Python 3.14.2 or newer. Ubuntu 26.04 already ships it.

Fork this repository on GitHub, then run these commands with your GitHub name:

```bash
sudo apt install git python3 python3-venv
git clone https://github.com/YOUR_NAME/home-assistant-HomeWhiz
cd home-assistant-HomeWhiz
python3 -m venv venv
source venv/bin/activate
pip install -r requirements_dev.txt
pre-commit install
```

Before you open a pull request, run the tests and the code checks:

```bash
pytest
pre-commit run --all-files
```
