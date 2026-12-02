#!/bin/bash

ls prices.txt
echo $?
ls missing.txt 2> /dev/null
echo $?
