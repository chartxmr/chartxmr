#!/bin/bash
sed -i 's/^DRY_RUN=.*/DRY_RUN=0/' /etc/chartxmr-bisq.env && grep '^DRY_RUN' /etc/chartxmr-bisq.env
systemctl restart chartxmr-bisq-reader && sleep 45 && journalctl -u chartxmr-bisq-reader -n 2 --no-pager | cut -c60-200
