# -*- coding: utf-8 -*-
"""`python -m local_llm …` = `bin/local-llm …`(`local_llm.cli`)。"""
import sys

from local_llm.cli import main

sys.exit(main(sys.argv[1:]))
