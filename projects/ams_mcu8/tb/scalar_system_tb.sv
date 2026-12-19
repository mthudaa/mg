// Physical scalar-port contract. Ideal analog model is a fast development gate;
// extracted transistor simulation and routed timing are separate qualifications.
module scalar_system_tb;
    reg clk=0, rst_n=0;
    always #500 clk=~clk;
    wire adc_busy,adc_done,adc_ready,adc_start,halted,fault,sample;
    wire [3:0] adc_data,dac_data,trial;
    wire [7:0] gpio_out,gpio_oe;
    reg [3:0] held=0;
    wire cmp=held>=trial;
    mcu8_firmware digital(
        .clk(clk),.rst_n(rst_n),.adc_busy(adc_busy),.adc_done(adc_done),
        .adc_ready(adc_ready),.adc_start(adc_start),.halted(halted),.fault(fault),
        .adc_data0(adc_data[0]),.adc_data1(adc_data[1]),
        .adc_data2(adc_data[2]),.adc_data3(adc_data[3]),
        .dac_data0(dac_data[0]),.dac_data1(dac_data[1]),
        .dac_data2(dac_data[2]),.dac_data3(dac_data[3]),
        .gpio_in0(1'b0),.gpio_in1(1'b1),.gpio_in2(1'b0),.gpio_in3(1'b1),
        .gpio_in4(1'b0),.gpio_in5(1'b1),.gpio_in6(1'b0),.gpio_in7(1'b1),
        .gpio_out0(gpio_out[0]),.gpio_out1(gpio_out[1]),
        .gpio_out2(gpio_out[2]),.gpio_out3(gpio_out[3]),
        .gpio_out4(gpio_out[4]),.gpio_out5(gpio_out[5]),
        .gpio_out6(gpio_out[6]),.gpio_out7(gpio_out[7]),
        .gpio_oe0(gpio_oe[0]),.gpio_oe1(gpio_oe[1]),
        .gpio_oe2(gpio_oe[2]),.gpio_oe3(gpio_oe[3]),
        .gpio_oe4(gpio_oe[4]),.gpio_oe5(gpio_oe[5]),
        .gpio_oe6(gpio_oe[6]),.gpio_oe7(gpio_oe[7]));
    sar4 converter(.clk(clk),.rst_n(rst_n),.start(adc_start),.cmp(cmp),
        .busy(adc_busy),.done(adc_done),.ready(adc_ready),
        .sample(sample),.trial(trial),.data(adc_data));
    always @(negedge sample) if(rst_n)held=dac_data;
    integer cycles=0,expected=0;
    reg [7:0] previous=0;
    initial begin #100;rst_n=1;end
    always @(negedge clk) if(rst_n) begin
        cycles=cycles+1;
        assert(!fault && !halted) else $fatal(1,"scalar firmware trapped");
        if(gpio_out!=previous && gpio_out[7]) begin
            assert(gpio_oe==8'hff && gpio_out[3:0]==4'(expected))
                else $fatal(1,"scalar loopback expected%0d got%0d",expected,gpio_out[3:0]);
            previous=gpio_out;expected=expected+1;
            if(expected==16)begin $display("Scalar firmware16codes PASS; ideal analog development model");$finish;end
        end
        if(cycles>50000)$fatal(1,"scalar firmware timeout");
    end
endmodule
