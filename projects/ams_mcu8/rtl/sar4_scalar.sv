// Scalar physical pins keep LEF/SPICE/Verilog names identical.
module sar4_scalar(input wire clk,rst_n,start,cmp,
    output wire busy,done,ready,sample,
    output wire trial0,trial1,trial2,trial3,data0,data1,data2,data3);
    wire [3:0] trial,data;
    reg reset_meta,reset_sync;
    always @(posedge clk or negedge rst_n)
      if(!rst_n) begin reset_meta<=0;reset_sync<=0;end
      else begin reset_meta<=1;reset_sync<=reset_meta;end
    sar4 control(.clk(clk),.rst_n(reset_sync),.start(start),.cmp(cmp),
                 .busy(busy),.done(done),.ready(ready),.sample(sample),.trial(trial),.data(data));
    assign {trial3,trial2,trial1,trial0}=trial;
    assign {data3,data2,data1,data0}=data;
endmodule
