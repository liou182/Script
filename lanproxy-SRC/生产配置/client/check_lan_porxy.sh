#!/bin/sh
source /etc/bashrc
source /etc/profile

# start service
Start_number=$(ps -ef|grep "/root/client/conf"|grep -v grep|wc -l)
Start_pid=$(ps -ef|grep "/root/client/conf"|grep -v grep|awk '{print $2}')
echo $Start_number
echo $Start_pid
if [ "$Start_number" -eq 0 ];then
	/root/client/bin/startup.sh
elif [ "$Start_number" -gt 1 ];then
	kill -9  $Start_pid
else
	echo “正常”
fi
