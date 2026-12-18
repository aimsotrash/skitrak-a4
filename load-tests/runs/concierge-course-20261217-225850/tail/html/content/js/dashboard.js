/*
   Licensed to the Apache Software Foundation (ASF) under one or more
   contributor license agreements.  See the NOTICE file distributed with
   this work for additional information regarding copyright ownership.
   The ASF licenses this file to You under the Apache License, Version 2.0
   (the "License"); you may not use this file except in compliance with
   the License.  You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
*/
var showControllersOnly = false;
var seriesFilter = "";
var filtersOnlySampleSeries = true;

/*
 * Add header in statistics table to group metrics by category
 * format
 *
 */
function summaryTableHeader(header) {
    var newRow = header.insertRow(-1);
    newRow.className = "tablesorter-no-sort";
    var cell = document.createElement('th');
    cell.setAttribute("data-sorter", false);
    cell.colSpan = 1;
    cell.innerHTML = "Requests";
    newRow.appendChild(cell);

    cell = document.createElement('th');
    cell.setAttribute("data-sorter", false);
    cell.colSpan = 3;
    cell.innerHTML = "Executions";
    newRow.appendChild(cell);

    cell = document.createElement('th');
    cell.setAttribute("data-sorter", false);
    cell.colSpan = 7;
    cell.innerHTML = "Response Times (ms)";
    newRow.appendChild(cell);

    cell = document.createElement('th');
    cell.setAttribute("data-sorter", false);
    cell.colSpan = 1;
    cell.innerHTML = "Throughput";
    newRow.appendChild(cell);

    cell = document.createElement('th');
    cell.setAttribute("data-sorter", false);
    cell.colSpan = 2;
    cell.innerHTML = "Network (KB/sec)";
    newRow.appendChild(cell);
}

/*
 * Populates the table identified by id parameter with the specified data and
 * format
 *
 */
function createTable(table, info, formatter, defaultSorts, seriesIndex, headerCreator) {
    var tableRef = table[0];

    // Create header and populate it with data.titles array
    var header = tableRef.createTHead();

    // Call callback is available
    if(headerCreator) {
        headerCreator(header);
    }

    var newRow = header.insertRow(-1);
    for (var index = 0; index < info.titles.length; index++) {
        var cell = document.createElement('th');
        cell.innerHTML = info.titles[index];
        newRow.appendChild(cell);
    }

    var tBody;

    // Create overall body if defined
    if(info.overall){
        tBody = document.createElement('tbody');
        tBody.className = "tablesorter-no-sort";
        tableRef.appendChild(tBody);
        var newRow = tBody.insertRow(-1);
        var data = info.overall.data;
        for(var index=0;index < data.length; index++){
            var cell = newRow.insertCell(-1);
            cell.innerHTML = formatter ? formatter(index, data[index]): data[index];
        }
    }

    // Create regular body
    tBody = document.createElement('tbody');
    tableRef.appendChild(tBody);

    var regexp;
    if(seriesFilter) {
        regexp = new RegExp(seriesFilter, 'i');
    }
    // Populate body with data.items array
    for(var index=0; index < info.items.length; index++){
        var item = info.items[index];
        if((!regexp || filtersOnlySampleSeries && !info.supportsControllersDiscrimination || regexp.test(item.data[seriesIndex]))
                &&
                (!showControllersOnly || !info.supportsControllersDiscrimination || item.isController)){
            if(item.data.length > 0) {
                var newRow = tBody.insertRow(-1);
                for(var col=0; col < item.data.length; col++){
                    var cell = newRow.insertCell(-1);
                    cell.innerHTML = formatter ? formatter(col, item.data[col]) : item.data[col];
                }
            }
        }
    }

    // Add support of columns sort
    table.tablesorter({sortList : defaultSorts});
}

$(document).ready(function() {

    // Customize table sorter default options
    $.extend( $.tablesorter.defaults, {
        theme: 'blue',
        cssInfoBlock: "tablesorter-no-sort",
        widthFixed: true,
        widgets: ['zebra']
    });

    var data = {"OkPercent": 99.80042409879007, "KoPercent": 0.1995759012099289};
    var dataset = [
        {
            "label" : "FAIL",
            "data" : data.KoPercent,
            "color" : "#FF6347"
        },
        {
            "label" : "PASS",
            "data" : data.OkPercent,
            "color" : "#9ACD32"
        }];
    $.plot($("#flot-requests-summary"), dataset, {
        series : {
            pie : {
                show : true,
                radius : 1,
                label : {
                    show : true,
                    radius : 3 / 4,
                    formatter : function(label, series) {
                        return '<div style="font-size:8pt;text-align:center;padding:2px;color:white;">'
                            + label
                            + '<br/>'
                            + Math.round10(series.percent, -2)
                            + '%</div>';
                    },
                    background : {
                        opacity : 0.5,
                        color : '#000'
                    }
                }
            }
        },
        legend : {
            show : true
        }
    });

    // Creates APDEX table
    createTable($("#apdexTable"), {"supportsControllersDiscrimination": true, "overall": {"data": [0.9520217080152672, 500, 1500, "Total"], "isController": false}, "titles": ["Apdex", "T (Toleration threshold)", "F (Frustration threshold)", "Label"], "items": [{"data": [0.9782016348773842, 500, 1500, "job outcome"], "isController": false}, {"data": [0.9794871794871794, 500, 1500, "submit"], "isController": false}, {"data": [1.0, 500, 1500, "poll"], "isController": false}, {"data": [0.009615384615384616, 500, 1500, "concierge end-to-end"], "isController": true}]}, function(index, item){
        switch(index){
            case 0:
                item = item.toFixed(3);
                break;
            case 1:
            case 2:
                item = formatDuration(item);
                break;
        }
        return item;
    }, [[0, 0]], 3);

    // Create statistics table
    createTable($("#statisticsTable"), {"supportsControllersDiscrimination": true, "overall": {"data": ["Total", 16034, 32, 0.1995759012099289, 26.001372084320817, 0, 6759, 15.0, 19.0, 29.0, 41.0, 67.25925055895567, 28.871001481022773, 13.670773048531615], "isController": false}, "titles": ["Label", "#Samples", "FAIL", "Error %", "Average", "Min", "Max", "Median", "90th pct", "95th pct", "99th pct", "Transactions/s", "Received", "Sent"], "items": [{"data": ["job outcome", 734, 16, 2.1798365122615806, 2.337874659400543, 0, 94, 0.0, 1.0, 18.25, 60.19999999999982, 3.1037384402657207, 0.17630560380186816, 0.0], "isController": false}, {"data": ["submit", 780, 16, 2.051282051282051, 36.6692307692308, 19, 173, 34.0, 42.0, 46.0, 166.0, 3.2743255099342194, 1.2325782532312974, 1.1130009285126585], "isController": false}, {"data": ["poll", 14474, 0, 0.0, 14.813873151858456, 8, 73, 15.0, 18.0, 19.0, 23.0, 60.9575310388976, 27.082076458028, 12.262940814465727], "isController": false}, {"data": ["concierge end-to-end", 780, 16, 2.051282051282051, 9629.87435897434, 26, 24887, 9292.0, 17062.7, 18715.75, 21779.249999999996, 3.249404275882755, 28.185632601470978, 13.23464640206587], "isController": true}]}, function(index, item){
        switch(index){
            // Errors pct
            case 3:
                item = item.toFixed(2) + '%';
                break;
            // Mean
            case 4:
            // Mean
            case 7:
            // Median
            case 8:
            // Percentile 1
            case 9:
            // Percentile 2
            case 10:
            // Percentile 3
            case 11:
            // Throughput
            case 12:
            // Kbytes/s
            case 13:
            // Sent Kbytes/s
                item = item.toFixed(2);
                break;
        }
        return item;
    }, [[0, 0]], 0, summaryTableHeader);

    // Create error table
    createTable($("#errorsTable"), {"supportsControllersDiscrimination": false, "titles": ["Type of error", "Number of errors", "% in errors", "% in all samples"], "items": [{"data": ["503/Service Unavailable", 16, 50.0, 0.09978795060496445], "isController": false}, {"data": ["503/agent=recap status=shed polls=13 cached=false degraded=false", 2, 6.25, 0.012473493825620557], "isController": false}, {"data": ["503/agent=ask status=shed polls=13 cached=false degraded=false", 2, 6.25, 0.012473493825620557], "isController": false}, {"data": ["503/agent=recap status=shed polls=12 cached=false degraded=false", 1, 3.125, 0.006236746912810278], "isController": false}, {"data": ["503/agent=ask status=shed polls=20 cached=false degraded=false", 2, 6.25, 0.012473493825620557], "isController": false}, {"data": ["503/agent=ask status=shed polls=14 cached=false degraded=false", 2, 6.25, 0.012473493825620557], "isController": false}, {"data": ["503/agent=ask status=shed polls=12 cached=false degraded=false", 3, 9.375, 0.018710240738430833], "isController": false}, {"data": ["503/agent=recap status=shed polls=23 cached=false degraded=false", 1, 3.125, 0.006236746912810278], "isController": false}, {"data": ["503/agent=ask status=shed polls=23 cached=false degraded=false", 3, 9.375, 0.018710240738430833], "isController": false}]}, function(index, item){
        switch(index){
            case 2:
            case 3:
                item = item.toFixed(2) + '%';
                break;
        }
        return item;
    }, [[1, 1]]);

        // Create top5 errors by sampler
    createTable($("#top5ErrorsBySamplerTable"), {"supportsControllersDiscrimination": false, "overall": {"data": ["Total", 16034, 32, "503/Service Unavailable", 16, "503/agent=ask status=shed polls=12 cached=false degraded=false", 3, "503/agent=ask status=shed polls=23 cached=false degraded=false", 3, "503/agent=recap status=shed polls=13 cached=false degraded=false", 2, "503/agent=ask status=shed polls=13 cached=false degraded=false", 2], "isController": false}, "titles": ["Sample", "#Samples", "#Errors", "Error", "#Errors", "Error", "#Errors", "Error", "#Errors", "Error", "#Errors", "Error", "#Errors"], "items": [{"data": ["job outcome", 734, 16, "503/agent=ask status=shed polls=12 cached=false degraded=false", 3, "503/agent=ask status=shed polls=23 cached=false degraded=false", 3, "503/agent=recap status=shed polls=13 cached=false degraded=false", 2, "503/agent=ask status=shed polls=13 cached=false degraded=false", 2, "503/agent=ask status=shed polls=20 cached=false degraded=false", 2], "isController": false}, {"data": ["submit", 780, 16, "503/Service Unavailable", 16, "", "", "", "", "", "", "", ""], "isController": false}, {"data": [], "isController": false}, {"data": [], "isController": false}]}, function(index, item){
        return item;
    }, [[0, 0]], 0);

});
