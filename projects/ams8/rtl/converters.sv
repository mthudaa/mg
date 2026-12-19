module sar8(input wire clk, rst_n, start, cmp_ge,
            output reg [7:0] trial, result, output reg busy, done);
    reg [7:0] mask;
    wire [7:0] accepted = cmp_ge ? trial : trial & ~mask;
    always @(posedge clk or negedge rst_n)
        if (!rst_n) begin
            mask <= 0; trial <= 0; result <= 0; busy <= 0; done <= 0;
        end else begin
            done <= 0;
            if (!busy && start) begin
                mask <= 8'h80; trial <= 8'h80; busy <= 1;
            end else if (busy) begin
                mask <= mask >> 1;
                trial <= accepted | (mask >> 1);
                if (mask == 1) begin
                    result <= accepted; busy <= 0; done <= 1;
                end
            end
        end
endmodule

module dac8(input wire clk, rst_n, load, input wire [7:0] data, output reg [7:0] code);
    always @(posedge clk or negedge rst_n)
        if (!rst_n) code <= 0;
        else if (load) code <= data;
endmodule
